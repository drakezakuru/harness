import { describe, expect, it } from "vitest";
import { contract, isOperation } from "../src/shared/contract";
import { categoryOfExit, EVENT_CHANNEL, FLOW_STEPS, parseRequest, RPC_CHANNEL } from "../src/shared/ipc";
import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const TASK = "00000000-0000-4000-8000-000000000103";
const RUN = "00000000-0000-0000-0000-0000000000a1";

describe("IPC contract v2", () => {
  it("exposes exactly two narrow channels", () => {
    expect([RPC_CHANNEL, EVENT_CHANNEL]).toEqual(["harness:rpc", "harness:event"]);
  });

  it("pins the three desktop flows to allowlisted contract steps", () => {
    expect(FLOW_STEPS.upload).toEqual(["sync.preview", "sync.upload"]);
    expect(FLOW_STEPS.download).toEqual(["sync.download", "sync.diff"]);
    expect(FLOW_STEPS.run).toEqual(["sync.preview", "task.run"]);
    for (const steps of Object.values(FLOW_STEPS)) {
      for (const op of steps) expect(isOperation(op)).toBe(true);
    }
    expect(Object.keys(contract.operations).length).toBeGreaterThanOrEqual(50);
  });

  it("never lets a renderer message carry argv, exec, env, paths, or auth.set", () => {
    const attempts = [
      { type: "invoke", op: "sync.preview", argv: ["sh", "-c", "id"] },
      { type: "invoke", op: "sync.preview", command: "rm -rf /" },
      { type: "invoke", op: "sync.preview", env: { LD_PRELOAD: "x" } },
      { type: "invoke", op: "sync.preview", path: "/etc/passwd" },
      { type: "stream.start", op: "task.follow", exec: "bash" },
      { type: "flow.start", flow: "upload", folderId: TASK, argv: ["-c"] },
      { type: "auth.set", password: "x", command: "id" },
      { type: "auth.set", password: "x" },
    ];
    for (const attempt of attempts) expect(() => parseRequest(attempt)).toThrow();
  });

  it("auth_set_from_renderer_rejected", () => {
    expect(() => parseRequest({ type: "auth.set", password: "my-password" })).toThrow();
    expect(parseRequest({ type: "auth.requestUnlock" })).toEqual({ type: "auth.requestUnlock" });
  });

  it("accepts only typed DTOs for streams, auth unlock, and invocations", () => {
    expect(parseRequest({ type: "invoke", op: "task.status", params: { taskId: TASK } })).toMatchObject({ op: "task.status" });
    expect(parseRequest({ type: "stream.start", op: "task.follow", params: { taskId: TASK } })).toMatchObject({ op: "task.follow" });
    expect(
      parseRequest({
        type: "flow.start",
        flow: "download",
        folderId: TASK,
        stagingId: "run-000000000000000000a1",
        runId: RUN,
      }),
    ).toMatchObject({ flow: "download" });
    expect(() => parseRequest({ type: "invoke", op: "task.follow" })).toThrow();
    expect(() => parseRequest({ type: "stream.start", op: "sync.preview" })).toThrow();
  });

  it("invoke_result_has_no_stderr and state_event_has_no_stderr", async () => {
    const root = mkdtempSync(join(tmpdir(), "hd-ipc-"));
    const events: unknown[] = [];
    try {
      const bridge = new LocalFolderBridge({
        cli: process.execPath,
        sessionDir: join(root, "sessions"),
        ownerApiBase: "https://owner.invalid",
        picker: { selectDirectory: async () => null },
        store: new ShellStore(join(root, "shell.json")),
        emit: (e) => events.push(e),
      });
      const res = await bridge.rpc({ type: "app.info" });
      expect(res.ok).toBe(true);
      if (res.ok) {
        expect("cli" in (res.data as Record<string, unknown>)).toBe(false);
        expect("stderrTail" in (res.data as Record<string, unknown>)).toBe(false);
      }
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("maps CLI exit codes to the documented error categories", () => {
    expect([0, 1, 2, 3, 4, 5, 6, 130, 99].map(categoryOfExit)).toEqual([
      "unknown", "partial", "usage", "conflict", "unavailable", "auth", "unknown", "interrupted", "unknown",
    ]);
    expect(contract.exitCodes).toEqual({
      0: "ok", 1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted",
    });
  });
});
