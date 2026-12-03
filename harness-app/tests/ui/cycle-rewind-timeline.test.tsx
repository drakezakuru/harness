// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DesktopClient } from "../../src/renderer/api/client";
import { LanguageProvider } from "../../src/renderer/i18n";
import type { CliFrame, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import RewindTimeline from "../../src/renderer/cycle/components/RewindTimeline";

afterEach(cleanup);

describe("RewindTimeline", () => {
  it("renders before-cycle and last-checkpoint points and previews rollback selection", () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-rw",
      folderId: "f-rw",
      folderToken: "sha256:rw",
      folderName: "rw-repo",
      draft: {
        goal: "Test rewind",
        preset: "custom",
        role: "lead",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "minutes",
        deadlineMinutes: 10,
        network: "denied",
        usageTracked: false,
        overrideBadge: false,
      },
    });
    const onSelect = vi.fn();

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <RewindTimeline onSelectPoint={onSelect} />
        </CycleProvider>
      </LanguageProvider>,
    );

    const beforeBtn = screen.getByRole("button", { name: "Before cycle" });
    const cpBtn = screen.getByRole("button", { name: "Last checkpoint (step 1)" });
    expect(beforeBtn).toBeTruthy();
    expect(cpBtn).toBeTruthy();

    fireEvent.click(cpBtn);
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ id: "last_checkpoint", step: 1 }));
    expect(screen.getByRole("status").textContent).toMatch(/preview rollback/i);
  });

  it("shows only listed real targets and requires a preview for the selected write", async () => {
    const folderId = "bb644dd9-ad75-47be-8817-5ad57b72614f", cycle = "c-rewind-real";
    const previewToken = "e0d36c79-3bea-4c81-9b07-aa0678b18f50";
    let mismatched = true;
    const ok = (type: string, fields: CliFrame): RpcResponse => ({ ok: true, data: { ok: true, frames: [{ type, ...fields }] } });
    const rpc = vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      if (request.type === "confirm.request") return { ok: true, data: { confirmed: true, confirmationId: "fixture-confirm" } };
      if (request.type !== "invoke") throw new Error(`Unexpected request: ${request.type}`);
      switch (request.op) {
        case "cycle.status": return ok(request.op, { cycles: [{ cycle, folderId, state: "completed", last_seq: 10, last_checkpoint: { write_seq: 3 } }] });
        case "cycle.rewindPoints": return ok(request.op, { cycle, points: [{ targetWriteSeq: 1, step: 1 }, { targetWriteSeq: 2, step: 4 }] });
        case "cycle.rollbackPreview": return ok(request.op, { cycle, targetWriteSeq: mismatched ? 1 : 2, previewToken,
          entries: [{ path: "message.txt", status: "safe", base_sha256: "2".repeat(64) }] });
        case "cycle.rollback": return ok(request.op, { cycle, targetWriteSeq: 2, applied: ["message.txt"] });
        default: throw new Error(`Unexpected operation: ${request.op}`);
      }
    });
    const client = new DesktopClient({ rpc, onEvent: () => () => {} });
    render(<LanguageProvider><CycleProvider client={client} folderId={folderId} initialEngineMode="real"><RewindTimeline /></CycleProvider></LanguageProvider>);

    const afterTwo = await screen.findByRole("button", { name: "After write #2" });
    expect(afterTwo.getAttribute("data-write-seq")).toBe("2");
    expect(screen.getByRole("button", { name: "After write #1" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "After write #3" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Before cycle" })).toBeNull();
    fireEvent.click(afterTwo);
    fireEvent.click(screen.getByRole("button", { name: "Preview rollback" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Invalid rollback preview for the selected target.");
    expect(screen.queryByRole("button", { name: "Apply rollback" })).toBeNull();

    mismatched = false;
    fireEvent.click(screen.getByRole("button", { name: "Preview rollback" }));
    fireEvent.click(await screen.findByRole("button", { name: "Apply rollback" }));
    expect(await screen.findByText("Applied: 1 · Kept: 0")).toBeTruthy();
    const params = { cycle, targetWriteSeq: 2, previewToken };
    expect(rpc).toHaveBeenCalledWith({ type: "invoke", op: "cycle.rollbackPreview", folderId, params: { cycle, targetWriteSeq: 2 } });
    expect(rpc).toHaveBeenCalledWith({ type: "confirm.request", op: "cycle.rollback", folderId, params });
    expect(rpc).toHaveBeenCalledWith({ type: "invoke", op: "cycle.rollback", folderId, params, confirmationId: "fixture-confirm" });
  });
});
