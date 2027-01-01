// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { DesktopClient } from "../../src/renderer/api/client";
import { BtwPopover, BtwProvider, useOptionalBtw } from "../../src/renderer/components/BtwPopover";
import { CycleProvider, useCycle, type CycleContextValue } from "../../src/renderer/cycle/store";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import Composer from "../../src/renderer/shell/Composer";
import CycleFeed from "../../src/renderer/shell/CycleFeed";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

const folder = { id: "00000000-0000-4000-8000-000000000015", name: "Receipt fixture" };
const cycleId = "c-p015-receipt";
const folderToken = "sha256:p015fixture";
const goal = "Keep the original run goal";
const queueStorage = "sqwidix:followup_queue_v1";
const frame = (op: string, fields: Record<string, unknown> = {}): RpcResponse => ({
  ok: true,
  data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" },
});
type InvokeRequest = Extract<RpcRequest, { type: "invoke" }>;

function mockDesktop(steer: (request: InvokeRequest) => RpcResponse | Promise<RpcResponse> = () => frame("cycle.steer")) {
  const listeners = new Set<(event: BridgeEvent) => void>();
  const rpc = vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
    if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
    if (request.type === "folder.list") return { ok: true, data: [folder] };
    if (request.type === "invoke") {
      if (request.op === "cycle.status") return frame(request.op, { cycles: [{
        cycle: cycleId, folderId: folder.id, folderToken, state: "running", goal, last_seq: 0, step: 0,
      }] });
      if (request.op === "cycle.steer") return steer(request);
      if (request.op === "cycle.btw") return frame(request.op, { answer: "Ephemeral host answer" });
      if (request.op === "cycle.diff") return frame(request.op, { cycle: cycleId, entries: [] });
    }
    throw new Error(`Unexpected fixture RPC: ${request.type}`);
  });
  return {
    rpc,
    onEvent(listener: (event: BridgeEvent) => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    dispatch(seq: number, event: string, fields: Record<string, unknown> = {}) {
      act(() => {
        for (const listener of listeners) listener({ kind: "cycle", cycle: cycleId, folderId: folder.id,
          envelope: { cycle: cycleId, seq, event, ...fields } });
      });
    },
  };
}

function HarnessContents({ api }: { api: { current: CycleContextValue | null } }) {
  const cycle = useCycle();
  api.current = cycle;
  const { language } = useI18n();
  const btw = useOptionalBtw();
  return <>
    {cycle.activeCycle && <CycleFeed run={cycle.activeCycle} language={language}
      openFiles={() => {}} openPlan={() => {}} openSubagent={() => {}} />}
    {cycle.error && <p role="alert">{cycle.error}</p>}
    <Composer />
    {btw && <BtwPopover entry={btw.entry} onClose={btw.close} />}
  </>;
}

function StudioCycle({ client, api }: { client: DesktopClient; api: { current: CycleContextValue | null } }) {
  const studio = useStudio();
  return <CycleProvider client={client} folderId={studio.folderId} initialEngineMode="real">
    <HarnessContents api={api} />
  </CycleProvider>;
}

async function mountHarness(desktop = mockDesktop(), options: { language?: "en" | "ru"; withBtw?: boolean } = {}) {
  const language = options.language ?? "en";
  localStorage.setItem("harness.studio.language.v1", language);
  const api: { current: CycleContextValue | null } = { current: null };
  const client = new DesktopClient(desktop);
  const contents = <StudioCycle client={client} api={api} />;
  render(<LanguageProvider><StudioProvider desktop={desktop}>
    {options.withBtw === false ? contents : <BtwProvider>{contents}</BtwProvider>}
  </StudioProvider></LanguageProvider>);
  const messageName = language === "ru" ? "Сообщение" : "Message";
  const input = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: messageName });
  await waitFor(() => {
    expect(api.current?.statusLoading).toBe(false);
    expect(input().placeholder).toBe(language === "ru" ? "Пишите дальше — сообщение встанет в очередь" : "Keep typing — message will be queued");
  });
  desktop.dispatch(1, "cycle.started");
  return { desktop, api: () => api.current!, input };
}

function requests(desktop: ReturnType<typeof mockDesktop>, op: string) {
  return desktop.rpc.mock.calls.map(([request]) => request).filter((request): request is InvokeRequest => request.type === "invoke" && request.op === op);
}

async function sendGuidance(harness: Awaited<ReturnType<typeof mountHarness>>, text = "Only inspect the renderer") {
  fireEvent.change(harness.input(), { target: { value: text } });
  fireEvent.keyDown(harness.input(), { key: "Enter", ctrlKey: true });
  await waitFor(() => expect(harness.input().value).toBe(""));
  const request = requests(harness.desktop, "cycle.steer").at(-1)!;
  expect(request.params).toEqual(expect.objectContaining({ cycle: cycleId, steerKind: "note", text }));
  expect(typeof request.params?.requestId).toBe("string");
  return String(request.params?.requestId);
}

const receiptRegion = (language: "en" | "ru" = "en") => ({ name: language === "ru" ? "Квитанции уточнений" : "Guidance receipts" });

beforeEach(() => localStorage.clear());
afterEach(() => { cleanup(); localStorage.clear(); });

it.each(["en", "ru"] as const)("shows only correlated host accepted → applied receipts, idempotently (%s)", async language => {
  const h = await mountHarness(mockDesktop(), { language });
  const requestId = await sendGuidance(h);
  expect(screen.queryByRole("region", receiptRegion(language))).toBeNull(); // RPC success is not a host receipt.
  const hostBody = { kind: "note", text: "RAW_HOST_TOOL_BODY", note: "RAW_HOST_TOOL_NOTE", goal: "Do not replace the goal" };
  h.desktop.dispatch(2, "steer.accepted", { ...hostBody, request_id: "foreign-request" });
  h.desktop.dispatch(3, "steer.applied", { ...hostBody, request_id: "foreign-request" });
  expect(screen.queryByRole("region", receiptRegion(language))).toBeNull();

  h.desktop.dispatch(4, "steer.accepted", { ...hostBody, request_id: requestId });
  const region = screen.getByRole("region", receiptRegion(language));
  const accepted = language === "ru" ? "Принято" : "Accepted";
  const applied = language === "ru" ? "Применено" : "Applied";
  expect(region.textContent).toContain(accepted);
  expect(region.textContent).toContain(requestId);
  expect(region.textContent).not.toContain(applied);
  for (const value of ["foreign-request", hostBody.text, hostBody.note]) expect(region.textContent).not.toContain(value);
  h.desktop.dispatch(4, "steer.accepted", { request_id: requestId }); // Replay of the same envelope.
  h.desktop.dispatch(5, "steer.accepted", { request_id: requestId }); // Duplicate at a newer seq.
  expect(within(region).getAllByRole("status")).toHaveLength(1);
  h.desktop.dispatch(6, "steer.applied", { request_id: "foreign-request" });
  expect(region.textContent).toContain(accepted);
  expect(region.textContent).not.toContain(applied);
  h.desktop.dispatch(7, "steer.applied", { ...hostBody, request_id: requestId });
  expect(region.textContent).toContain(applied);
  h.desktop.dispatch(7, "steer.applied", { request_id: requestId });
  h.desktop.dispatch(8, "steer.applied", { request_id: requestId });
  h.desktop.dispatch(9, "steer.accepted", { request_id: requestId }); // Never downgrade applied.
  expect(within(region).getAllByRole("status")).toHaveLength(1);
  expect(region.textContent).toContain(applied);
  expect(region.textContent).not.toContain(accepted);
  expect(h.api().activeCycle?.goal).toBe(goal);
  expect(document.querySelector(".hc-user")?.textContent).toContain(goal);
  expect(h.api().activeCycle?.steps).toEqual([]);
});

it("tracks two local request IDs independently instead of applying the last receipt to both", async () => {
  const h = await mountHarness();
  const first = await sendGuidance(h, "First local note");
  const second = await sendGuidance(h, "Second local note");
  expect(first).not.toBe(second);
  h.desktop.dispatch(2, "steer.accepted", { request_id: first });
  h.desktop.dispatch(3, "steer.accepted", { request_id: second });
  h.desktop.dispatch(4, "steer.applied", { request_id: first });
  const statuses = within(screen.getByRole("region", receiptRegion())).getAllByRole("status");
  expect(statuses).toHaveLength(2);
  expect(statuses.find(row => row.textContent?.includes(first))?.textContent).toContain("Applied");
  expect(statuses.find(row => row.textContent?.includes(second))?.textContent).toContain("Accepted");
  expect(statuses.find(row => row.textContent?.includes(second))?.textContent).not.toContain("Applied");
});

it("correlates host events arriving before the steer RPC resolves", async () => {
  let resolve!: (response: RpcResponse) => void;
  const pending = new Promise<RpcResponse>(done => { resolve = done; });
  const h = await mountHarness(mockDesktop(() => pending));
  fireEvent.change(h.input(), { target: { value: "Note with an early host event" } });
  fireEvent.keyDown(h.input(), { key: "Enter", ctrlKey: true });
  const requestId = String(requests(h.desktop, "cycle.steer")[0]?.params?.requestId);
  h.desktop.dispatch(2, "steer.accepted", { request_id: requestId });
  h.desktop.dispatch(3, "steer.applied", { request_id: requestId });
  await act(async () => { resolve(frame("cycle.steer")); });
  expect(h.input().value).toBe("");
  const receipt = screen.getByRole("region", receiptRegion());
  expect(receipt.textContent).toContain(requestId);
  expect(receipt.textContent).toContain("Applied");
});

it("keeps a false-RPC draft and ignores subsequent receipts for that refused request", async () => {
  const h = await mountHarness(mockDesktop(() => ({ ok: true, data: {
    ok: false, op: "cycle.steer", exitCode: 1, frames: [], text: "",
  } })));
  fireEvent.change(h.input(), { target: { value: "Keep this refused draft" } });
  fireEvent.keyDown(h.input(), { key: "Enter", metaKey: true });
  await screen.findByRole("alert");
  const requestId = String(requests(h.desktop, "cycle.steer")[0]?.params?.requestId);
  expect(h.input().value).toBe("Keep this refused draft");
  h.desktop.dispatch(2, "steer.accepted", { request_id: requestId });
  h.desktop.dispatch(3, "steer.applied", { request_id: requestId });
  expect(screen.queryByRole("region", receiptRegion())).toBeNull();
  expect(h.api().activeCycle?.goal).toBe(goal);
});

it.each(["finished", "stopped"] as const)("does not infer applied from a %s cycle or a late event", async event => {
  const h = await mountHarness();
  const requestId = await sendGuidance(h);
  h.desktop.dispatch(2, "steer.accepted", { request_id: requestId });
  h.desktop.dispatch(3, event, { partial: false, stop_reason: "finish", reason: "user", effect: "applied" });
  h.desktop.dispatch(4, "steer.applied", { request_id: requestId });
  const region = screen.getByRole("region", receiptRegion());
  expect(region.textContent).toContain("Accepted");
  expect(region.textContent).not.toContain("Applied");
  expect(h.api().activeCycle?.goal).toBe(goal);
});

it.each(["ctrl", "meta", "explicit", "enter"] as const)("keeps /btw ephemeral through %s, never steer or queue", async action => {
  const h = await mountHarness();
  const queueBefore = localStorage.getItem(queueStorage);
  const historyBefore = localStorage.getItem("sqwidix:conversations_v1");
  fireEvent.change(h.input(), { target: { value: "/btw Why this approach?" } });
  if (action === "explicit") {
    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(screen.getByRole("button", { name: "Send guidance now (Ctrl+Enter)" }));
  } else {
    fireEvent.keyDown(h.input(), { key: "Enter", ctrlKey: action === "ctrl", metaKey: action === "meta" });
  }
  await waitFor(() => expect(h.input().value).toBe(""));
  expect(requests(h.desktop, "cycle.steer")).toHaveLength(0);
  const popover = await screen.findByRole("complementary", { name: "Side question (/btw)" });
  expect(popover.getAttribute("data-ephemeral")).toBe("true");
  expect(popover.textContent).toContain("Ephemeral host answer");
  expect(requests(h.desktop, "cycle.btw")[0]?.params).toEqual({ cycle: cycleId, text: "Why this approach?" });
  expect(h.api().followupsFor(folderToken, "default").items).toEqual([]);
  expect(localStorage.getItem(queueStorage)).toBe(queueBefore);
  expect(localStorage.getItem("sqwidix:conversations_v1")).toBe(historyBefore);
  expect(h.api().activeCycle?.goal).toBe(goal);
  expect(screen.queryByRole("region", receiptRegion())).toBeNull();
});

it.each(["ctrl", "meta", "explicit", "enter"] as const)("does not mutate /btw through %s without a side-answer provider", async action => {
  const h = await mountHarness(mockDesktop(), { withBtw: false });
  const queueBefore = localStorage.getItem(queueStorage);
  fireEvent.change(h.input(), { target: { value: "/btw Keep this a side question" } });
  if (action === "explicit") {
    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(screen.getByRole("button", { name: "Send guidance now (Ctrl+Enter)" }));
  } else {
    fireEvent.keyDown(h.input(), { key: "Enter", ctrlKey: action === "ctrl", metaKey: action === "meta" });
  }
  await act(async () => {});
  expect(h.input().value).toBe("/btw Keep this a side question");
  expect(requests(h.desktop, "cycle.steer")).toHaveLength(0);
  expect(requests(h.desktop, "cycle.btw")).toHaveLength(0);
  expect(h.api().followupsFor(folderToken, "default").items).toEqual([]);
  expect(localStorage.getItem(queueStorage)).toBe(queueBefore);
  expect(h.api().activeCycle?.goal).toBe(goal);
});

it("keeps a new task queued without auto-steer, and leaves its exact queue row untouched by guidance", async () => {
  const h = await mountHarness();
  fireEvent.change(h.input(), { target: { value: "A separate new task" } });
  fireEvent.keyDown(h.input(), { key: "Enter" });
  await waitFor(() => expect(h.input().value).toBe(""));
  expect(h.api().followupsFor(folderToken, "default").items.map(item => item.goal)).toEqual(["A separate new task"]);
  expect(requests(h.desktop, "cycle.steer")).toHaveLength(0);
  expect(h.desktop.rpc.mock.calls.some(([request]) => request.type === "stream.start")).toBe(false);
  const persistedQueue = localStorage.getItem(queueStorage);
  const requestId = await sendGuidance(h);
  h.desktop.dispatch(2, "steer.accepted", { request_id: requestId });
  h.desktop.dispatch(3, "steer.applied", { request_id: requestId });
  expect(localStorage.getItem(queueStorage)).toBe(persistedQueue);
  expect(h.api().followupsFor(folderToken, "default").items.map(item => item.goal)).toEqual(["A separate new task"]);
  expect(h.api().activeCycle?.goal).toBe(goal);
});
