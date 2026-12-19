// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import App from "../../src/renderer/App";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider } from "../../src/renderer/cycle/store";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleInspectorPanel } from "../../src/renderer/cycle/components/CyclePanel";

// W046-05: the Start cycle form is gone. The composer starts the cycle: Enter sends
// {text, approval, phase, budget, model} (contract 4) and the message is the goal.
const folder = { id: "a3557a15-d28c-40dc-9cef-0920afc35747", name: "Demo repo" };
const token = "sha256:0123456789abcdef";
const invokeFrame = (op: string, fields: Record<string, unknown> = {}): RpcResponse => ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });
const error = (message: string): RpcResponse => ({ ok: false, error: { category: "conflict", code: "blocked", message, exitCode: null } });

function mockDesktop(handle: (r: RpcRequest) => RpcResponse | Promise<RpcResponse>) {
  let subscriber: ((e: BridgeEvent) => void) | undefined;
  const rpc = vi.fn(async (r: RpcRequest): Promise<RpcResponse> => {
    if (r.type === "app.info") return { ok: true, data: { version: "1", profile: "missing", platform: "linux", operations: [] } };
    if (r.type === "folder.list") return { ok: true, data: [folder] };
    return handle(r);
  });
  return { rpc, onEvent(listener: (event: BridgeEvent) => void) { subscriber = listener; return () => { subscriber = undefined; }; },
    dispatch(cycle: string, seq: number, event: string, fields: Record<string, unknown> = {}) {
      act(() => subscriber?.({ kind: "cycle", cycle, folderId: folder.id, envelope: { cycle, event, seq, ...fields } }));
    },
  };
}
const message = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });

afterEach(() => { cleanup(); localStorage.clear(); });

it("starts only the host from the composer, renders sequenced events, revises/approves and steers without losing a rejected composer draft", async () => {
  let cycle = "", reject = true;
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "cycle.status") return invokeFrame(r.op, { cycles: [] });
    if (r.type === "invoke" && r.op === "cycle.grant") return invokeFrame(r.op, { folderToken: token });
    if (r.type === "stream.start" && r.op === "cycle.start") { cycle = String(r.params?.cycle); return { ok: true, data: { streamId: "stream" } }; }
    if (r.type === "confirm.request" && r.op === "cycle.planApprove") return { ok: true, data: { confirmed: true, confirmationId: "approved" } };
    if (r.type === "invoke" && r.op === "cycle.planApprove") return invokeFrame(r.op);
    if (r.type === "invoke" && r.op === "cycle.btw") return invokeFrame(r.op, { answer: "Side reply only." });
    if (r.type === "invoke" && r.op === "cycle.steer") return reject ? error("Steer refused") : invokeFrame(r.op);
    throw new Error(`unexpected ${r.type}`);
  });
  localStorage.setItem("sqwidix:cycles_real", "true");
  render(<App desktop={desktop} />);
  await screen.findByText(folder.name, { selector: ".hc-folder" });
  const composer = message();
  // There is no Start cycle form: the access mode «Только план» is a composer chip.
  expect(screen.queryByRole("region", { name: /cycle launch configuration/i })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /^Access mode:/i }));
  fireEvent.click(screen.getByRole("menuitemradio", { name: /^Plan only/i }));
  fireEvent.change(composer, { target: { value: "Check this repository" } });
  fireEvent.keyDown(composer, { key: "Enter" });
  await waitFor(() => expect(cycle).not.toBe(""));
  expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "stream.start", op: "cycle.start", folderId: folder.id,
    params: { text: "Check this repository", approval: "careful", phase: "plan", cycle } }));
  expect(screen.queryByText(/local simulation/)).toBeNull();

  // The engine writes the plan read-only; the owner reviews it in the composer area.
  const plan = { plan_id: "p1", files_planned: ["docs/example.md"], summary: "Host generated plan" };
  desktop.dispatch(cycle, 1, "cycle.started");
  desktop.dispatch(cycle, 2, "plan.ready", plan);
  const planCard = await screen.findByRole("region", { name: "Pre-edit plan review" });
  expect(within(planCard).getByTestId("plan-preview").textContent).toContain("Host generated plan");
  // A revision is the owner's own answer → plan.approve {decision: revise, note}.
  fireEvent.focus(planCard.querySelector("input")!);
  fireEvent.change(planCard.querySelector("input")!, { target: { value: "Keep the diff small" } });
  fireEvent.click(within(planCard).getByRole("button", { name: "Revise plan" }));
  await waitFor(() => expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "cycle.planApprove", confirmationId: "approved", folderId: folder.id,
    params: { cycle, planId: "p1", planDecision: "revise", note: "Keep the diff small" } })));
  // Acknowledgement is not a sidecar event: the card reports the sent decision until the next plan.
  expect((await screen.findByTestId("plan-sent")).textContent).toContain("Revision requested");
  desktop.dispatch(cycle, 3, "plan.approved", { plan_id: "p1", decision: "revise" });
  desktop.dispatch(cycle, 2, "plan.ready", plan); // replay from the follow subscriber
  desktop.dispatch(cycle, 4, "plan.ready", { ...plan, plan_id: "p2", summary: "Revised plan" });
  const revised = await screen.findByRole("region", { name: "Pre-edit plan review" });
  fireEvent.click(within(revised).getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "cycle.planApprove", params: { cycle, planId: "p2", planDecision: "approve" } })));
  // Approve exits plan mode and starts implementation with the rights of the chosen access mode.
  expect((await screen.findByTestId("plan-sent")).textContent).toContain("Plan approved");
  desktop.dispatch(cycle, 5, "plan.approved", { plan_id: "p2", decision: "approve" });
  await waitFor(() => expect(screen.queryByTestId("plan-sent")).toBeNull());

  // The question replaces the composer (W046-09); a custom answer goes through cycle.answer.
  desktop.dispatch(cycle, 6, "question", { question_id: "q1", text: "Which file?", options: [] });
  const question = await screen.findByRole("region", { name: "Owner question" });
  fireEvent.change(within(question).getByLabelText("Custom answer…"), { target: { value: "Docs" } });
  fireEvent.click(within(question).getByRole("button", { name: "Send answer" }));
  await waitFor(() => expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "cycle.answer", folderId: folder.id, params: { cycle, questionId: "q1", text: "Docs" } })));
  desktop.dispatch(cycle, 7, "question.answered", { question_id: "q1", by: "owner", answer: "Docs" });
  await waitFor(() => expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull());

  // /btw is a side question; it never steers.
  fireEvent.change(message(), { target: { value: "/btw Any side notes?" } });
  fireEvent.keyDown(message(), { key: "Enter" });
  const popover = await screen.findByRole("complementary", { name: "Side question (/btw)" });
  expect(popover.textContent).toContain("Side reply only.");
  expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "cycle.btw", folderId: folder.id, params: { cycle, text: "Any side notes?" } }));
  expect(desktop.rpc.mock.calls.some(([r]) => r.type === "invoke" && r.op === "cycle.steer")).toBe(false);
  fireEvent.click(within(popover).getByRole("button", { name: "Close side answer" }));
  expect(screen.queryByRole("complementary", { name: "Side question (/btw)" })).toBeNull();

  // A steer is an explicit action now (Ctrl+Enter or the + menu); a refused steer keeps the draft.
  fireEvent.change(message(), { target: { value: "Inspect only the docs" } });
  fireEvent.keyDown(message(), { key: "Enter", ctrlKey: true });
  expect((await screen.findByRole("alert")).textContent).toContain("Steer refused");
  expect(message().value).toBe("Inspect only the docs");
  reject = false;
  fireEvent.keyDown(message(), { key: "Enter", ctrlKey: true });
  await waitFor(() => expect(message().value).toBe(""));
  expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "cycle.steer", folderId: folder.id,
    params: expect.objectContaining({ cycle, steerKind: "note", text: "Inspect only the docs" }) }));

  // While the cycle runs, a plain Enter queues the message instead of steering.
  fireEvent.change(message(), { target: { value: "Then review the notes" } });
  fireEvent.keyDown(message(), { key: "Enter" });
  await waitFor(() => expect(message().value).toBe(""));
  expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "invoke" && r.op === "cycle.steer")).toHaveLength(2);

  desktop.dispatch(cycle, 8, "heartbeat", { idle: "stalled",
    claims: [{ path: "notes.txt", worker_id: "worker2", tab_id: "tab2", expires_at: Date.now() / 1000 + 60 }] });
  expect(await screen.findByText("Worker stalled")).toBeTruthy();
  desktop.dispatch(cycle, 9, "finished", { partial: false, stop_reason: "finish", summary: "Done",
    suggestions: [{ label: "Review notes", prompt: "Review the notes." }] });
  fireEvent.click(await screen.findByRole("button", { name: "Review notes" }));
  expect(message().value).toBe("Review the notes.");
});

it("hydrates a resumable terminal cycle and resumes it directly with the same folder and cycle", async () => {
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "cycle.status") return invokeFrame(r.op, { cycles: [{ cycle: "cycle-old", folderId: folder.id,
      folderToken: token, state: "crashed", goal: "Recover this run", resumable: true, last_seq: 41, step: 16, role: "lead", permission: "ask" }] });
    if (r.type === "invoke" && r.op === "cycle.grant") return invokeFrame(r.op, { folderToken: token });
    if (r.type === "stream.start" && r.op === "cycle.start") return { ok: true, data: { streamId: "resume-stream" } };
    throw new Error(`unexpected ${r.type}`);
  });
  const client = new DesktopClient(desktop), fake = new FakeCycleTransport();
  const fakeSubscribe = vi.spyOn(fake, "subscribe"), fakeStart = vi.spyOn(fake, "startCycle");
  render(<CycleProvider client={client} folderId={folder.id} initialEngineMode="real" fakeTransport={fake}><CycleInspectorPanel /></CycleProvider>);
  const resume = await screen.findByRole<HTMLButtonElement>("button", { name: "Resume" });
  await waitFor(() => expect(resume.disabled).toBe(false));
  expect(desktop.rpc.mock.calls.some(([r]) => r.type === "stream.start")).toBe(false);
  // W046-05: Resume relaunches from the checkpoint directly — no form to confirm.
  fireEvent.click(resume);
  await waitFor(() => expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "stream.start", op: "cycle.start", folderId: folder.id,
    params: expect.objectContaining({ cycle: "cycle-old", resume: true, text: "Recover this run" }) })));
  desktop.dispatch("cycle-old", 42, "cycle.resumed");
  // R-16: the state is shown once, in the badge; the heading no longer repeats it.
  const status = screen.getByRole("region", { name: "Cycle status" });
  expect(within(status).getByRole("heading", { name: "Cycle" })).toBeTruthy();
  expect(status.querySelector(".badge[data-state='running']")?.textContent).toBe("running");
  expect(fakeSubscribe).not.toHaveBeenCalled();
  expect(fakeStart).not.toHaveBeenCalled();
});

it("does not request status in fake mode", async () => {
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "presets.list") return invokeFrame(r.op, { presets: [] });
    throw new Error("No call expected");
  });
  render(<App desktop={desktop} />);
  await screen.findByText(folder.name, { selector: ".hc-folder" });
  expect(desktop.rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "presets.list" }));
  expect(desktop.rpc.mock.calls.some(([r]) => r.type === "invoke" && r.op === "cycle.status")).toBe(false);
});
