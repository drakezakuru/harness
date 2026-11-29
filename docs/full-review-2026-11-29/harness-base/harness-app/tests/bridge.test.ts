import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { BridgeEvent, RpcResponse } from "../src/shared/ipc";

const mocked = vi.hoisted(() => ({
  calls: [] as Array<{ op: string; built: { argv: string[]; stdin?: string }; limits: { cwd?: string; env?: Record<string, string | undefined> } }>,
  overrides: new Map<string, unknown>(),
}));

vi.mock("../src/main/runner", () => ({
  invokeCli: vi.fn(async (_cli: string, op: string, built: { argv: string[]; stdin?: string }, limits: { cwd?: string; env?: Record<string, string | undefined> }) => {
    mocked.calls.push({ op, built, limits });
    return mocked.overrides.get(op) ?? { ok: true, code: 0, frames: [{ type: `${op}.frame` }], text: "", stderrTail: "" };
  }),
  declaredTimeout: () => 1000,
}));

import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import { parseRequest } from "../src/shared/ipc";

describe("desktop bridge flows", () => {
  let root: string;
  let bridge: LocalFolderBridge;
  let events: BridgeEvent[];
  let folderId: string;

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), "hd-bridge-"));
    const work = join(root, "work");
    mkdirSync(work, { recursive: true });
    const key = join(root, "id_ed25519");
    const hosts = join(root, "known_hosts");
    writeFileSync(key, "key");
    writeFileSync(hosts, "host");
    const store = new ShellStore(join(root, "shell.json"));
    folderId = store.addFolder(work, "work").id;
    events = [];
    bridge = new LocalFolderBridge({
      cli: "/usr/local/bin/harness", sessionDir: join(root, "sessions"), ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => work }, store, keyFile: key, knownHosts: hosts,
      emit: (event) => { events.push(event); },
    });
    mocked.calls.length = 0;
    mocked.overrides.clear();
  });

  afterEach(() => rmSync(root, { recursive: true, force: true }));

  const rpc = (request: unknown) => bridge.rpc(request) as Promise<RpcResponse>;
  const progress = () => events.filter((event) => event.kind === "progress") as Array<Extract<BridgeEvent, { kind: "progress" }>>;
  const until = async (predicate: () => boolean, timeout = 1500) => {
    const start = Date.now();
    while (!predicate()) {
      if (Date.now() - start > timeout) throw new Error("flow did not settle");
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  };

  it("upload: preview issues the grant, upload consumes it, progress is emitted for both steps", async () => {
    const response = await rpc({ type: "flow.start", flow: "upload", folderId: folderId });
    expect(response.ok).toBe(true);
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    expect(mocked.calls.map((call) => call.op)).toEqual(["sync.preview", "sync.upload"]);
    expect(progress().map((event) => `${event.step}:${event.state}`)).toEqual([
      "sync.preview:running", "sync.preview:done", "sync.upload:running", "sync.upload:done", "complete:done",
    ]);
    expect(progress().every((event) => event.flowId === flowId && event.flow === "upload")).toBe(true);
  });

  it("mutations require a preceding grant and preview is single-use", async () => {
    const denied = await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId: folderId });
    expect(denied.ok).toBe(false);
    if (!denied.ok) expect(denied.error).toMatchObject({ category: "forbidden", code: "grant_missing" });
    expect((await rpc({ type: "invoke", op: "sync.preview", params: {}, folderId: folderId })).ok).toBe(true);
    expect((await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId: folderId })).ok).toBe(true);
    const second = await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId: folderId });
    expect(second.ok).toBe(false);
  });

  it("download: diff grant is issued by the flow and unlocks a later apply", async () => {
    mocked.overrides.set("sync.diff", { ok: true, code: 0, frames: [{ type: "sync.diff", entries: [] }], text: "", stderrTail: "" });
    const response = await rpc({ type: "flow.start", flow: "download", folderId: folderId, stagingId: "run-000000000000000000a1", runId: "00000000-0000-0000-0000-0000000000a1" });
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    expect(mocked.calls.map((call) => call.op)).toEqual(["sync.download", "sync.diff"]);
    const applied = await rpc({ type: "invoke", op: "sync.apply", params: { stagingId: "run-000000000000000000a1", files: ["src/a.py"] }, folderId: folderId });
    expect(applied.ok).toBe(true);
  });

  it("run: the prompt crosses as stdin, never as an argv token", async () => {
    const prompt = "--offline --config /etc/passwd";
    const response = await rpc({
      type: "flow.start", flow: "run", folderId: folderId, prompt, commandId: "00000000-0000-0000-0000-0000000000c1",
    });
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    const launched = mocked.calls.find((call) => call.op === "task.run");
    expect(launched?.built.stdin).toBe(prompt);
    expect(launched?.built.argv).not.toContain(prompt);
    expect(launched?.built.argv).toContain("-");
  });

  it("doctor is a read-only allowlisted operation and the password stays in the child environment only", async () => {
    expect((await rpc({ type: "invoke", op: "doctor" })).ok).toBe(true);
    expect(mocked.calls.at(-1)?.op).toBe("doctor");
    await rpc({ type: "auth.set", password: "synthetic-password" });
    await rpc({ type: "invoke", op: "sync.preview", params: {}, folderId: folderId });
    expect(mocked.calls.at(-1)?.limits.env?.HARNESS_OWNER_PASSWORD).toBe("synthetic-password");
    expect(JSON.stringify(events)).not.toContain("synthetic-password");
  });

  it("flow.start accepts only typed DTOs", () => {
    expect(parseRequest({ type: "flow.start", flow: "upload", folderId: folderId })).toMatchObject({ flow: "upload" });
    for (const bad of [
      { type: "flow.start", flow: "upload" },
      { type: "flow.start", flow: "upload", folderId: "not-a-uuid", runId: "x" },
      { type: "flow.start", flow: "upload", folderId: folderId, exec: "rm -rf /" },
      { type: "flow.start", flow: "download", folderId: folderId, stagingId: "../x", runId: "00000000-0000-0000-0000-0000000000a1" },
      { type: "flow.start", flow: "run", folderId: folderId, prompt: "", commandId: "00000000-0000-0000-0000-0000000000c1" },
    ]) expect(() => parseRequest(bad)).toThrow();
  });
});
