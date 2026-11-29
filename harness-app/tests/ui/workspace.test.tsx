// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../../src/renderer/App";
import catalogFixture from "../fixtures/parity-catalog.json";
import type { BridgeEvent, InvokeResult, RpcRequest, RpcResponse } from "../../src/shared/ipc";

afterEach(cleanup);

function invoked(frames: InvokeResult["frames"] = []): InvokeResult {
  return { ok: true, op: "x", exitCode: 0, frames, text: "", stderrTail: "" };
}

function fakeDesktop() {
  const folders: Array<{ id: string; name: string }> = [];
  const listeners = new Set<(event: BridgeEvent) => void>();
  const calls: RpcRequest[] = [];
  let emit: (event: BridgeEvent) => void = () => undefined;
  const api = {
    calls,
    folders,
    emit,
    rpc: vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      calls.push(request);
      if (request.type === "app.info") {
        return { ok: true, data: { version: "0.1.0", platform: "test", profile: "configured", cli: "harness", operations: [] } };
      }
      if (request.type === "folder.list") return { ok: true, data: [...folders] };
      if (request.type === "folder.choose") {
        const folder = { id: "00000000-0000-4000-8000-0000000000f1", name: "Проект" };
        folders.push(folder);
        return { ok: true, data: folder };
      }
      if (request.type === "flow.start") return { ok: true, data: { flowId: "flow-1" } };
      if (request.type === "invoke") {
        const op = request.op;
        if (op === "parity.catalog") return { ok: true, data: invoked([{ type: "parity.catalog", version: 1, actions: catalogFixture.actions }]) };
        if (op === "sync.preview") return { ok: true, data: invoked([{ type: "sync.preview", entries: [{ path: "src/a.py", status: "added", unified_diff: "+print(1)" }] }]) };
        if (op === "sync.diff") return { ok: true, data: invoked([{
          type: "sync.diff", entries: [
            { path: "src/a.py", status: "conflict", unified_diff: "-old\n+new" },
            { path: "docs/x.md", status: "modified" },
          ],
        }]) };
        if (op === "sync.apply") return { ok: true, data: invoked([{ type: "sync.apply", rollback_id: "rb-1", status: "complete" }]) };
        if (op === "doctor") return { ok: true, data: invoked([{ type: "doctor", ok: true }]) };
        if (op.startsWith("parity.")) {
          return { ok: true, data: invoked([{ type: "parity.result", action: (request.params as { parityAction?: string })?.parityAction ?? "", data: [] }]) };
        }
      }
      return { ok: true, data: {} };
    }),
    onEvent: (listener: (event: BridgeEvent) => void) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
  emit = (event: BridgeEvent) => { act(() => { for (const listener of listeners) listener(event); }); };
  api.emit = emit;
  return api;
}

async function chooseFolder() {
  fireEvent.click(screen.getByRole("button", { name: "Выбрать папку" }));
  await screen.findByText("Проект");
}

describe("workspace IDE", () => {
  it("renders the three panes and switches parity sections", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    expect(screen.getByLabelText("Workspace and server dock")).toBeTruthy();
    expect(screen.getByLabelText("Chat, plan and diff inspector")).toBeTruthy();
    expect(screen.getByLabelText("Subagent and server inspector")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Находки" }));
    expect(await screen.findByRole("heading", { name: "Разведка и находки" })).toBeTruthy();
  });

  it("binds the folder chosen in the native dialog", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    await chooseFolder();
    expect(desktop.calls.some((call) => call.type === "folder.choose")).toBe(true);
  });

  it("preview fills the diff viewer, download reports server changes", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    await chooseFolder();
    fireEvent.click(screen.getAllByRole("button", { name: "Preview" })[0]!);
    fireEvent.click(screen.getByRole("button", { name: /^Diff/ }));
    expect(await screen.findByText("src/a.py")).toBeTruthy();
    expect(screen.getByText("добавлен")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("staging id"), { target: { value: "run-000000000000000000a1" } });
    fireEvent.change(screen.getByLabelText("run id"), { target: { value: "00000000-0000-0000-0000-0000000000a1" } });
    fireEvent.click(screen.getByRole("button", { name: "Download & Diff" }));
    const flow = desktop.calls.find((call) => call.type === "flow.start" && call.flow === "download");
    expect(flow).toMatchObject({ stagingId: "run-000000000000000000a1", runId: "00000000-0000-0000-0000-0000000000a1" });
    desktop.emit({ kind: "progress", flowId: "flow-1", flow: "download", step: "sync.diff", state: "done" });
    await waitFor(() => expect(desktop.calls.some((call) => call.type === "invoke" && call.op === "sync.diff")).toBe(true));
    expect(await screen.findByText("конфликт")).toBeTruthy();
  });

  it("upload shows live progress emitted by the bridge", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    await chooseFolder();
    fireEvent.click(screen.getAllByRole("button", { name: "Upload" })[0]!);
    expect(desktop.calls.some((call) => call.type === "flow.start" && call.flow === "upload")).toBe(true);
    desktop.emit({ kind: "progress", flowId: "flow-1", flow: "upload", step: "sync.upload", state: "running" });
    expect(screen.getByText(/upload: sync.upload/)).toBeTruthy();
    desktop.emit({ kind: "progress", flowId: "flow-1", flow: "upload", step: "sync.upload", state: "done" });
    await waitFor(() => expect(screen.queryByText(/upload: sync.upload/)).toBeNull());
  });

  it("doctor result is visible in the dock", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    fireEvent.click(screen.getByRole("button", { name: "Doctor" }));
    expect((await screen.findByRole("status")).textContent).toContain("doctor: ok");
  });

  it("chat sends the prompt as a guarded run flow", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    await chooseFolder();
    fireEvent.change(screen.getByLabelText("сообщение главному агенту"), { target: { value: "сделай задачу" } });
    fireEvent.click(screen.getByRole("button", { name: "Отправить на workspace" }));
    const flow = desktop.calls.find((call) => call.type === "flow.start" && call.flow === "run");
    expect(flow).toMatchObject({ prompt: "сделай задачу" });
    expect((flow as { commandId?: string }).commandId).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("steer targets the selected task through the typed catalog client", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    fireEvent.change(screen.getByLabelText("task id"), { target: { value: "00000000-0000-4000-8000-000000000103" } });
    fireEvent.click(screen.getByRole("button", { name: "Привязать" }));
    fireEvent.change(screen.getByLabelText("steer директива"), { target: { value: "сначала тесты" } });
    fireEvent.click(screen.getByRole("button", { name: "Steer" }));
    await waitFor(() => expect(desktop.calls.some((call) => call.type === "invoke" && call.op === "parity.plain"
      && (call.params as { parityAction?: string }).parityAction === "task.steer")).toBe(true));
    expect(screen.getByText(/steer:/)).toBeTruthy();
  });

  it("D3/D4/D5: cancel status, task search input, and inspector no-task state render", async () => {
    const desktop = fakeDesktop();
    render(<App desktop={desktop} />);
    expect(screen.getByText("Задача не выбрана")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Задачи и дерево" }));
    expect(await screen.findByLabelText("поиск по истории")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("task id"), { target: { value: "00000000-0000-4000-8000-000000000104" } });
    fireEvent.click(screen.getByRole("button", { name: "Привязать" }));
    fireEvent.click(screen.getByRole("button", { name: "Отменить" }));
    await waitFor(() => expect(screen.getByText(/cancel:/)).toBeTruthy());
  });
});
