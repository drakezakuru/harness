// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { LanguageProvider } from "../../src/renderer/i18n";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider } from "../../src/renderer/cycle/store";
import { CycleInspectorPanel } from "../../src/renderer/cycle/components/CyclePanel";

const folder = { id: "a3557a15-d28c-40dc-9cef-0920afc35747", name: "Demo repo" };
const token = "sha256:0123456789abcdef";
const invokeFrame = (op: string, fields: Record<string, unknown> = {}): RpcResponse =>
  ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });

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

afterEach(() => { cleanup(); localStorage.clear(); });

async function renderStoppedCycle() {
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "cycle.status") return invokeFrame(r.op, { cycles: [{ cycle: "cycle-unk", folderId: folder.id,
      folderToken: token, session: "same-session", state: "running", goal: "Guarded action", resumable: true, last_seq: 40, step: 4, role: "lead", permission: "ask" }] });
    if (r.type === "invoke" && r.op === "cycle.grant") return invokeFrame(r.op, { folderToken: token });
    throw new Error(`unexpected ${r.type}`);
  });
  const client = new DesktopClient(desktop);
  render(
    <LanguageProvider>
      <CycleProvider client={client} folderId={folder.id} initialEngineMode="real">
        <CycleInspectorPanel />
      </CycleProvider>
    </LanguageProvider>,
  );
  await screen.findByRole("region", { name: /^(Cycle status|Статус цикла)$/ });
  desktop.dispatch("cycle-unk", 41, "stopped", {
    reason: "interrupt", partial: true, aborted: true, effect: "unknown", aborted_step: 4,
    last_checkpoint: { step: 3 },
  });
  return desktop;
}

it("shows the unknown-effect cause and asks for a decision before repeating (en)", async () => {
  await renderStoppedCycle();
  const banner = await screen.findByTestId("unknown-effect-banner");
  expect(banner.getAttribute("role")).toBe("alert");
  expect(banner.textContent).toContain("Outcome of the stopped action is unknown");
  expect(banner.textContent).toContain("reason: interrupt");
  expect(banner.textContent).toContain("step 4");
  expect(banner.textContent).toContain("decide whether to repeat that action");
  expect((await screen.findByTestId("checkpoint-status")).textContent)
    .toContain("Checkpoint available");
});

it("показывает причину неизвестного исхода и запрашивает решение (ru)", async () => {
  localStorage.setItem("harness.studio.language.v1", "ru");
  await renderStoppedCycle();
  const banner = await screen.findByTestId("unknown-effect-banner");
  expect(banner.textContent).toContain("Исход остановленного действия неизвестен");
  expect(banner.textContent).toContain("причина: interrupt");
  expect(banner.textContent).toContain("шаг 4");
  expect(banner.textContent).toContain("прежде чем повторять");
  expect((await screen.findByTestId("checkpoint-status")).textContent)
    .toContain("Контрольная точка доступна");
});

it("P017 restores the unknown-effect warning from status without replay or automatic resume", async () => {
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "cycle.status") return invokeFrame(r.op, { cycles: [{ cycle: "cycle-unk", folderId: folder.id,
      folderToken: token, state: "stopped", session: "same-session", goal: "Guarded action", resumable: true,
      last_seq: 41, step: 4, role: "lead", permission: "ask", partial: true, stop_reason: "interrupt",
      effect: "unknown", aborted: true, aborted_step: 4, last_checkpoint: { step: 3 }, budget: { steps: 7 } }] });
    throw new Error(`unexpected ${r.type}`);
  });
  render(<LanguageProvider><CycleProvider client={new DesktopClient(desktop)} folderId={folder.id} initialEngineMode="real">
    <CycleInspectorPanel />
  </CycleProvider></LanguageProvider>);
  expect((await screen.findByTestId("unknown-effect-banner")).textContent).toContain("reason: interrupt");
  expect(desktop.rpc.mock.calls.filter(([r]) => "op" in r && (r.op === "cycle.start" || r.op === "cycle.grant"))).toHaveLength(0);
});

it("repeated resume clicks launch exactly one stream", async () => {
  let starts = 0;
  const desktop = mockDesktop(r => {
    if (r.type === "invoke" && r.op === "cycle.status") return invokeFrame(r.op, { cycles: [{ cycle: "cycle-rpt", folderId: folder.id,
      folderToken: token, state: "stopped", goal: "Repeat resume", resumable: true, last_seq: 7, step: 2, role: "lead", permission: "ask" }] });
    if (r.type === "invoke" && r.op === "cycle.grant") return invokeFrame(r.op, { folderToken: token });
    if (r.type === "stream.start" && r.op === "cycle.start") { starts += 1; return { ok: true, data: { streamId: "stream-rpt" } }; }
    throw new Error(`unexpected ${r.type}`);
  });
  const client = new DesktopClient(desktop);
  render(
    <LanguageProvider>
      <CycleProvider client={client} folderId={folder.id} initialEngineMode="real">
        <CycleInspectorPanel />
      </CycleProvider>
    </LanguageProvider>,
  );
  // W046-05: Resume relaunches from the checkpoint directly — there is no form to confirm any more.
  const resume = await screen.findByRole<HTMLButtonElement>("button", { name: "Resume" });
  await waitFor(() => expect(resume.disabled).toBe(false));
  fireEvent.click(resume);
  fireEvent.click(resume);
  fireEvent.click(resume);
  await waitFor(() => expect(starts).toBe(1));
  await new Promise(resolve => setTimeout(resolve, 60));
  expect(starts).toBe(1);
  expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start")).toHaveLength(1);
});
