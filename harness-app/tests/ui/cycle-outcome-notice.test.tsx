// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { DesktopClient } from "../../src/renderer/api/client";
import { LanguageProvider } from "../../src/renderer/i18n";
import CyclePanel from "../../src/renderer/cycle/components/CyclePanel";
import { CYCLE_OUTCOME_STORAGE_KEY } from "../../src/renderer/cycle/components/CycleOutcomeNotice";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import type { CycleState } from "../../src/renderer/cycle/types";

const FOLDER = "a3557a15-d28c-40dc-9cef-0920afc35747";
const TOKEN = "sha256:0123456789abcdef";
const CYCLE = "cycle-live";
const keyFor = (cycle: string, folder = FOLDER, token = TOKEN) => JSON.stringify([folder, token, cycle]);
const frame = (op: string, fields: Record<string, unknown> = {}): RpcResponse =>
  ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });
const row = (cycle: string, state: CycleState, lastSeq: unknown, extra: Record<string, unknown> = {}) => ({
  cycle, folderId: FOLDER, folderToken: TOKEN, state, last_seq: lastSeq,
  goal: "synthetic fixture goal", session: "fixture-session", ...extra,
});

function fixture(initialRows: Record<string, unknown>[]) {
  let statusRows = initialRows;
  let listener: ((event: BridgeEvent) => void) | undefined;
  const rpc = vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
    if (request.type === "invoke" && request.op === "cycle.status") return frame(request.op, { cycles: statusRows });
    if (request.type === "invoke" && request.op === "cycle.grant") return frame(request.op, { folderToken: TOKEN });
    if (request.type === "stream.start" && request.op === "cycle.start") return { ok: true, data: { streamId: "fixture-stream" } };
    throw new Error(`Unexpected fixture request: ${request.type}`);
  });
  const client = new DesktopClient({
    rpc,
    onEvent(callback: (event: BridgeEvent) => void) {
      listener = callback;
      return () => { listener = undefined; };
    },
  });
  return {
    client, rpc,
    setRows(rows: Record<string, unknown>[]) { statusRows = rows; },
    emit(cycle: string, seq: unknown, event: string, fields: Record<string, unknown> = {}, folderId = FOLDER) {
      act(() => listener?.({ kind: "cycle", cycle, folderId, envelope: { cycle, event, seq, ...fields } }));
    },
  };
}

function FixtureControls() {
  const cycle = useCycle();
  return <>
    <span data-testid="fixture-status-loading">{String(cycle.statusLoading)}</span>
    <button type="button" onClick={cycle.retryStatus}>Refresh fixture status</button>
    <button type="button" onClick={() => { void cycle.relaunchCycle(cycle.activeCycle?.cycle ?? ""); }}>Resume fixture</button>
  </>;
}

function tree(desktop: ReturnType<typeof fixture>, panelFolder = FOLDER) {
  return <LanguageProvider>
    <CycleProvider client={desktop.client} initialEngineMode="real" folderId={FOLDER}>
      <FixtureControls />
      <CyclePanel folderId={panelFolder} folderName="Fixture repo" />
    </CycleProvider>
  </LanguageProvider>;
}

async function settled() {
  await waitFor(() => expect(screen.getByTestId("fixture-status-loading").textContent).toBe("false"));
}

async function mount(desktop: ReturnType<typeof fixture>, panelFolder = FOLDER) {
  const view = render(tree(desktop, panelFolder));
  await settled();
  return view;
}

function stored(): { v: number; records: { key: string; seq: number; kind: string; dismissed: boolean }[] } | null {
  const raw = localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY);
  return raw === null ? null : JSON.parse(raw);
}

const notice = () => screen.queryByTestId("cycle-outcome-notice");
const refresh = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Refresh fixture status" }));
  await settled();
};

afterEach(() => {
  cleanup();
  localStorage.clear();
  sessionStorage.clear();
});

describe("CycleOutcomeNotice wired to CycleProvider and realCycleReducer", () => {
  it.each([
    ["completed", "finished", { partial: false, stop_reason: "finish", summary: "HOSTILE-SUMMARY" }, "Cycle completed"],
    ["stopped", "stopped", { reason: "user", stopReason: "HOSTILE-REASON" }, "Cycle stopped"],
    ["error", "error", { fatal: true, code: "fixture_error", message: "HOSTILE-ERROR" }, "Cycle ended with an error"],
    ["crashed", "error", { fatal: true, code: "crash", message: "HOSTILE-CRASH" }, "Cycle crashed"],
  ] as const)("maps a genuine %s transition and handles replay/dismissal without authority", async (kind, event, fields, copy) => {
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    const desktop = fixture([row(CYCLE, "running", 10)]);
    const view = await mount(desktop);
    expect(notice()).toBeNull();

    desktop.emit(CYCLE, 11, event, fields);
    const element = notice();
    expect(element).not.toBeNull();
    expect(element?.getAttribute("role")).toBe("status");
    expect(element?.getAttribute("aria-live")).toBe("off");
    expect(element?.getAttribute("data-cycle-outcome")).toBe(kind);
    expect(within(element!).getByText(copy, { selector: "span" })).toBeTruthy();
    expect(element?.textContent).not.toContain("HOSTILE");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(focus).not.toHaveBeenCalled();

    desktop.emit(CYCLE, 11, event, fields); // stream replay, rejected by the existing seq deduper
    desktop.setRows([row(CYCLE, kind, 11)]);
    await refresh(); // a same-seq status snapshot and parent provider render
    expect(screen.getAllByTestId("cycle-outcome-notice")).toHaveLength(1);
    expect(stored()?.records).toEqual([{ key: keyFor(CYCLE), seq: 11, kind, dismissed: false }]);

    fireEvent.click(within(element!).getByRole("button", { name: "Dismiss" }));
    desktop.emit(CYCLE, 11, event, fields);
    await refresh();
    expect(notice()).toBeNull();
    expect(stored()?.records[0]?.dismissed).toBe(true);
    expect(focus).not.toHaveBeenCalled();
    expect(desktop.rpc.mock.calls.every(([request]) => request.type === "invoke" && request.op === "cycle.status")).toBe(true);

    view.unmount();
    const archived = fixture([row(CYCLE, kind, 11)]);
    await mount(archived);
    expect(notice()).toBeNull();
  });

  it("keeps a cold archived terminal silent, but accepts a controlled new run transition", async () => {
    const desktop = fixture([row("cycle-archived", "crashed", 41)]);
    const view = await mount(desktop);
    expect(notice()).toBeNull();

    desktop.setRows([row("cycle-archived", "crashed", 41)]);
    await refresh();
    expect(notice()).toBeNull();
    view.unmount();
    const reopened = fixture([row("cycle-archived", "crashed", 41)]);
    await mount(reopened);
    expect(notice()).toBeNull();

    reopened.emit("cycle-new", 1, "cycle.started");
    expect(notice()).toBeNull();
    reopened.emit("cycle-new", 2, "finished", { partial: false, stop_reason: "finish" });
    expect(within(notice()!).getByText("Cycle completed", { selector: "span" })).toBeTruthy();
    expect(screen.getAllByTestId("cycle-outcome-notice")).toHaveLength(1);
  });

  it("isolates independent cycles and foreign-folder events", async () => {
    const desktop = fixture([
      row("cycle-a", "running", 5),
      row("cycle-b", "waiting_review", 9),
    ]);
    await mount(desktop);
    desktop.emit("cycle-a", 6, "stopped", { reason: "user" });
    expect(notice()?.getAttribute("data-cycle-outcome")).toBe("stopped");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));

    desktop.emit("cycle-b", 10, "error", { fatal: true, code: "fixture_error" });
    expect(notice()?.getAttribute("data-cycle-outcome")).toBe("error");
    expect(screen.getAllByTestId("cycle-outcome-notice")).toHaveLength(1);
    desktop.emit("cycle-b", 11, "finished", { partial: false, stop_reason: "finish" }, "foreign-folder");
    expect(screen.getAllByTestId("cycle-outcome-notice")).toHaveLength(1);
    expect(stored()?.records).toHaveLength(2);
    expect(new Set(stored()?.records.map(record => record.key))).toEqual(new Set([keyFor("cycle-a"), keyFor("cycle-b")]));
  });

  it.each([0, -1, 4, 5.5, Number.MAX_SAFE_INTEGER + 1, true, "6", Number.NaN, Number.POSITIVE_INFINITY])(
    "fails closed for invalid terminal seq %s", async (seq) => {
      const desktop = fixture([row(CYCLE, "running", 5)]);
      await mount(desktop);
      desktop.emit(CYCLE, seq, "finished", { partial: false, stop_reason: "finish" });
      expect(notice()).toBeNull();
      expect(localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)).toBeNull();
    });

  it.each(["{not-json", "x".repeat(32_769)])("treats malformed persisted state as unavailable", async (raw) => {
    localStorage.setItem(CYCLE_OUTCOME_STORAGE_KEY, raw);
    const desktop = fixture([row(CYCLE, "running", 1)]);
    await mount(desktop);
    desktop.emit(CYCLE, 2, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()).toBeNull();
    expect(desktop.rpc.mock.calls.every(([request]) => request.type === "invoke" && request.op === "cycle.status")).toBe(true);
  });

  it("ignores unsupported states, empty identities, and folder-token replacement", async () => {
    const unknown = fixture([{ ...row("cycle-unknown", "running", 1), state: "future-terminal-state" }]);
    const unknownView = await mount(unknown);
    expect(notice()).toBeNull();
    unknownView.unmount();

    const empty = fixture([row("", "running", 1, { folderToken: "" })]);
    const emptyView = await mount(empty);
    empty.emit("", 2, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()).toBeNull();
    expect(localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)).toBeNull();
    emptyView.unmount();

    const replaced = fixture([row(CYCLE, "running", 1)]);
    await mount(replaced);
    replaced.setRows([row(CYCLE, "completed", 2, { folderToken: "sha256:foreign-token" })]);
    await refresh();
    expect(notice()).toBeNull();
    expect(stored()?.records).toEqual([{ key: keyFor(CYCLE, FOLDER, "sha256:foreign-token"), seq: 2, kind: "completed", dismissed: false }]);
  });

  it("rejects duplicate handled identities without discarding unrelated persisted history", async () => {
    const handled = { key: keyFor(CYCLE), seq: 2, kind: "completed", dismissed: true };
    const unrelated = { key: keyFor("cycle-other", "other-folder", "sha256:other"), seq: 7, kind: "completed", dismissed: true };
    const raw = JSON.stringify({ v: 1, records: [handled, handled, unrelated] });
    localStorage.setItem(CYCLE_OUTCOME_STORAGE_KEY, raw);
    const desktop = fixture([row(CYCLE, "running", 1), row("cycle-independent", "running", 4)]);
    const view = await mount(desktop);

    // Actual public path: running@1 becomes completed@2 even though that canonical
    // outcome was already handled. Corrupt duplicate history must not be forgotten.
    desktop.emit(CYCLE, 2, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()).toBeNull();
    expect(localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)).toBe(raw);
    expect(stored()?.records).toContainEqual(unrelated);

    // A genuinely new run in the same folder retains the other task's ambiguity fence
    // and the unrelated record while following its normal present/dismiss contract.
    desktop.emit("cycle-independent", 5, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()?.getAttribute("data-cycle-outcome")).toBe("completed");
    let records = stored()!.records;
    expect(records.filter(record => record.key === handled.key)).toEqual([handled, handled]);
    expect(records).toContainEqual(unrelated);
    expect(records).toContainEqual({ key: keyFor("cycle-independent"), seq: 5, kind: "completed", dismissed: false });
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    records = stored()!.records;
    expect(records.filter(record => record.key === handled.key)).toEqual([handled, handled]);
    expect(records).toContainEqual(unrelated);
    expect(records).toContainEqual({ key: keyFor("cycle-independent"), seq: 5, kind: "completed", dismissed: true });

    view.unmount();
    await mount(fixture([row(CYCLE, "completed", 2), row("cycle-independent", "completed", 5)]));
    expect(notice()).toBeNull();
  });

  it("refuses ordinary admission when 32 fenced identities exhaust capacity", async () => {
    const records = Array.from({ length: 32 }, (_, index) => ({
      key: keyFor(`ambiguous-${index}`, `folder-${index}`, `token-${index}`),
      seq: 1, kind: "completed", dismissed: true,
    })).flatMap(record => [record, record]);
    expect(records).toHaveLength(64);
    const raw = JSON.stringify({ v: 1, records });
    expect(new TextEncoder().encode(raw).length).toBeLessThan(32_768);
    localStorage.setItem(CYCLE_OUTCOME_STORAGE_KEY, raw);
    const desktop = fixture([row(CYCLE, "running", 1)]);
    await mount(desktop);

    desktop.emit(CYCLE, 2, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()).toBeNull();
    expect(localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)).toBe(raw);
  });

  it("preserves unrelated valid records and never reflects hostile payload fields", async () => {
    const unrelated = { key: keyFor("cycle-other", "other-folder", "sha256:other"), seq: 7, kind: "completed", dismissed: true };
    localStorage.setItem(CYCLE_OUTCOME_STORAGE_KEY, JSON.stringify({ v: 1, records: [unrelated, { key: 4, seq: true }] }));
    const desktop = fixture([row(CYCLE, "running", 1, {
      goal: "HOSTILE-GOAL", model: "HOSTILE-MODEL", provider: "HOSTILE-PROVIDER",
    })]);
    await mount(desktop);
    desktop.emit(CYCLE, 2, "error", {
      fatal: true, code: "crash", message: "HOSTILE-ERROR", path: "/HOSTILE-PATH",
      goal: "HOSTILE-GOAL", authorization: "HOSTILE-HEADER",
    });
    expect(within(notice()!).getByText("Cycle crashed", { selector: "span" })).toBeTruthy();
    expect(notice()?.textContent).not.toContain("HOSTILE");
    const raw = localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)!;
    expect(raw).not.toContain("HOSTILE");
    expect(stored()?.records).toContainEqual(unrelated);
    expect(stored()?.records).toContainEqual({ key: keyFor(CYCLE), seq: 2, kind: "crashed", dismissed: false });
  });

  it("allows a genuine resumed lifecycle only at a higher ledger sequence", async () => {
    const desktop = fixture([row(CYCLE, "running", 40, { permission: "ask", approval: "careful", phase: "build" })]);
    await mount(desktop);
    desktop.emit(CYCLE, 41, "stopped", { reason: "user", resumable: true, session: "fixture-session" });
    expect(notice()?.getAttribute("data-cycle-outcome")).toBe("stopped");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));

    fireEvent.click(screen.getByRole("button", { name: "Resume fixture" }));
    await waitFor(() => expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "stream.start", op: "cycle.start" })));
    desktop.emit(CYCLE, 42, "cycle.resumed");
    expect(notice()).toBeNull();
    const callsBeforeOutcome = desktop.rpc.mock.calls.length;
    desktop.emit(CYCLE, 43, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()?.getAttribute("data-cycle-outcome")).toBe("completed");
    expect(stored()?.records).toEqual([{ key: keyFor(CYCLE), seq: 43, kind: "completed", dismissed: false }]);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(desktop.rpc.mock.calls).toHaveLength(callsBeforeOutcome);
  });

  it("does not resurrect a handled notice after folder reselection", async () => {
    const desktop = fixture([row(CYCLE, "running", 1)]);
    const view = await mount(desktop);
    desktop.emit(CYCLE, 2, "finished", { partial: false, stop_reason: "finish" });
    expect(notice()).not.toBeNull();

    view.rerender(tree(desktop, "another-folder"));
    expect(notice()).toBeNull();
    view.rerender(tree(desktop, FOLDER));
    expect(notice()).toBeNull();
  });

  it("bounds retained run identities and serialized state", async () => {
    const desktop = fixture([]);
    await mount(desktop);
    for (let index = 0; index < 35; index++) {
      const cycle = `cycle-${index}`;
      desktop.emit(cycle, 1, "cycle.started");
      desktop.emit(cycle, 2, "finished", { partial: false, stop_reason: "finish" });
    }
    const raw = localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY)!;
    const records = stored()!.records;
    expect(records).toHaveLength(32);
    expect(new TextEncoder().encode(raw).length).toBeLessThanOrEqual(32_768);
    expect(records.map(record => JSON.parse(record.key)[2])).toEqual(Array.from({ length: 32 }, (_, index) => `cycle-${index + 3}`));
    expect(screen.getAllByTestId("cycle-outcome-notice")).toHaveLength(1);
  });
});
