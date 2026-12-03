// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider } from "../../src/renderer/cycle/store";
import CyclePanel from "../../src/renderer/cycle/components/CyclePanel";
import type { CliFrame, RpcRequest, RpcResponse } from "../../src/shared/ipc";

const folderId = "a3557a15-d28c-40dc-9cef-0920afc35747", cycle = "cycle-done";
const previewToken = "101243a9-cef0-4014-9ddf-07bacd252c75";
const ok = (op: string, fields: CliFrame, partial = false): RpcResponse => ({ ok: true, data: { ok: !partial, op, exitCode: partial ? 3 : 0, frames: [{ type: op, ...fields }], text: "" } });
afterEach(cleanup);

it("loads a cycle diff and redacted export; rollback omits safe files from explicit resolutions", async () => {
  let confirmed = true;
  const rpc = vi.fn(async (r: RpcRequest): Promise<RpcResponse> => {
    if (r.type === "confirm.request") return { ok: true, data: confirmed ? { confirmed, confirmationId: "confirm" } : { confirmed } };
    if (r.type !== "invoke") throw new Error(`unexpected ${r.type}`);
    switch (r.op) {
      case "cycle.status": return ok(r.op, { cycles: [{ cycle, folderId, folderToken: "sha256:0123456789abcdef", state: "completed", stopReason: "finish", last_seq: 8 }] });
      case "cycle.diff": return ok(r.op, { entries: [{ path: "docs/edited.md", status: "modified" }] });
      case "cycle.export": return ok(r.op, { content: "Redacted demo export", format: "markdown" });
      case "cycle.rewindPoints": return ok(r.op, { cycle, points: [{ targetWriteSeq: 0, step: 0 }] });
      case "cycle.rollbackPreview": return ok(r.op, { cycle, targetWriteSeq: 0, previewToken, entries: [
        { path: "docs/edited.md", status: "safe", base_sha256: "1111111111111111", current_sha256: "2222222222222222", expected_result_sha256: "2222222222222222" },
        { path: "docs/conflict.md", status: "unsafe", base_sha256: null, current_sha256: "3333333333333333", expected_result_sha256: "2222222222222222", requires_resolution: true },
        { path: "docs/ignored.md", status: "ignored" },
      ] });
      case "cycle.rollback": return ok(r.op, { applied: [], kept: ["docs/conflict.md"], conflicts: ["docs/edited.md"] }, true);
      default: throw new Error(`unexpected ${r.op}`);
    }
  });
  const client = new DesktopClient({ rpc, onEvent: () => () => {} });
  render(<CycleProvider client={client} initialEngineMode="real"><CyclePanel folderId={folderId} folderName="Example" /></CycleProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "View cycle diff" }));
  expect(await screen.findByText("docs/edited.md")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Export cycle" }));
  expect(await screen.findByDisplayValue("Redacted demo export")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: "Before cycle" }));
  fireEvent.click(screen.getByRole("button", { name: "Preview rollback" }));
  expect(await screen.findByRole("region", { name: "Three-way rollback preview" })).toBeTruthy();
  const apply = screen.getByRole<HTMLButtonElement>("button", { name: "Apply rollback" });
  expect(apply.disabled).toBe(true);
  fireEvent.change(screen.getByRole("combobox", { name: "Resolution for docs/conflict.md" }), { target: { value: "keep_current" } });
  expect(apply.disabled).toBe(false);
  confirmed = false;
  fireEvent.click(apply);
  await waitFor(() => expect(apply.disabled).toBe(false));
  expect(rpc.mock.calls.some(([r]) => r.type === "invoke" && r.op === "cycle.rollback")).toBe(false);
  confirmed = true;
  fireEvent.click(apply);
  expect((await screen.findByRole("alert")).textContent).toContain("Rollback incomplete");
  expect(rpc).toHaveBeenCalledWith({ type: "invoke", op: "cycle.rollback", folderId, confirmationId: "confirm", params: { cycle, targetWriteSeq: 0, previewToken, resolutions: { "docs/conflict.md": "keep_current" } } });
});
