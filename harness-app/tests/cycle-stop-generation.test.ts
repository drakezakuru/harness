import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { GrantLedger } from "../src/main/cycle/grants";
import { CycleSupervisor } from "../src/main/cycle/supervisor";
import type { RpcReply, SidecarCallbacks, SidecarLike } from "../src/main/cycle/sidecar-process";
import { ShellStore } from "../src/main/store";
import { parseRequest } from "../src/shared/ipc";

const CYCLE = "c-stop-generation";
const FOLDER = "00000000-0000-4000-8000-000000000001";
const launch = { text: "Check stop ownership", approval: "careful", phase: "build" };
const roots: string[] = [];
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }); });

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

function fixture(startReply?: Promise<RpcReply>) {
  const root = mkdtempSync(join(tmpdir(), "sq-stop-generation-"));
  roots.push(root);
  const workspace = join(root, "work");
  mkdirSync(workspace);
  const attempts: Array<{ callbacks: SidecarCallbacks; stops: Array<{ mode: string; reason?: string }> }> = [];
  const sidecarFactory = (_cli: string, _argv: readonly string[], _cwd: string, callbacks: SidecarCallbacks): SidecarLike => {
    const attempt = { callbacks, stops: [] as Array<{ mode: string; reason?: string }> };
    attempts.push(attempt);
    return {
      async sendCommand(cmd) {
        if (attempts[0] === attempt && cmd.cmd === "start" && startReply) return startReply;
        return { v: 1, id: "reply", cmd: String(cmd.cmd), ok: true, result: { session: "same-session" } };
      },
      async stop(mode, reason) { attempt.stops.push({ mode, reason }); },
      async forceKill() { callbacks.onExit(0, null); },
    };
  };
  const sessionDir = join(root, "state");
  const createSupervisor = () => new CycleSupervisor({ cli: "sqwidix", sessionDir,
    configForFolder: () => "fixture.toml", grants: new GrantLedger(), sidecarFactory });
  const supervisor = createSupervisor();
  const start = async (resume = false, host = supervisor, folderId = FOLDER) => {
    host.grantCycle({ folderId, folderPath: workspace, params: launch });
    return host.startCycle({ folderId, folderPath: workspace, params: { ...launch, cycle: CYCLE, ...(resume ? { resume: true } : {}) } });
  };
  const terminal = (index = 0) => {
    const { callbacks } = attempts[index]!;
    callbacks.onEvent({ event: "checkpoint", seq: 1, step: 1, session: "same-session", path: "checkpoint.json", durable: true });
    callbacks.onEvent({ event: "stopped", seq: 2, reason: "user", partial: true });
    callbacks.onExit(0, null);
  };
  const status = (host = supervisor) => host.status({ folderId: FOLDER, folderPath: workspace, params: { cycle: CYCLE } }).frames[0]!;
  return { root, workspace, sessionDir, attempts, sidecarFactory, supervisor, createSupervisor, start, terminal, status };
}

describe("P016 stop requests belong to one host attempt, not the cycle/session", () => {
  it("does not deliver one delayed G1 request (or its repeat) to same-cycle same-session G2", async () => {
    const f = fixture();
    const first = await f.start();
    const request = { op: "cycle.stop" as const, folderId: FOLDER, params: {
      cycle: CYCLE, stopMode: "graceful", expectedGeneration: first.frames[0]!.generation,
    } };
    // Retain the complete G1 request before dispatch; no host target lookup has happened yet.
    const delivery = deferred<void>();
    const pending = delivery.promise.then(() => f.supervisor.forwardCommand(request)).catch(error => error);
    f.terminal();
    await f.start(true);
    delivery.resolve();
    const result = await pending;
    const repeated = await f.supervisor.forwardCommand(request).catch(error => error);
    expect(f.attempts[1]!.stops).toHaveLength(0);
    expect(result).toMatchObject({ code: "stale_generation" });
    expect(repeated).toMatchObject({ code: "stale_generation" });
    expect(f.status()).toMatchObject({ state: "running", session: "same-session" });
  });

  it("publishes the host generation in start and status and replaces it on resume", async () => {
    const f = fixture();
    const first = await f.start();
    const generation = first.frames[0]!.generation;
    expect(generation).toEqual(expect.any(String));
    expect(f.status()).toMatchObject({ generation });
    f.terminal();
    const second = await f.start(true);
    expect(second.frames[0]!.generation).toEqual(expect.any(String));
    expect(second.frames[0]!.generation).not.toBe(generation);
    expect(f.status()).toMatchObject({ generation: second.frames[0]!.generation });
  });

  it("keeps first and double stop bound to G1 without manufacturing a terminal state", async () => {
    const f = fixture();
    const first = await f.start();
    const request = { op: "cycle.stop" as const, folderId: FOLDER, params: {
      cycle: CYCLE, stopMode: "interrupt", expectedGeneration: first.frames[0]!.generation,
    } };
    const ack = await f.supervisor.forwardCommand(request);
    expect(ack.frames[0]).toMatchObject({ status: "stopping" });
    expect(f.attempts[0]!.stops).toEqual([{ mode: "interrupt", reason: "user" }]);
    expect(f.status().state).toBe("running");
    await f.supervisor.forwardCommand(request);
    expect(f.status().state).toBe("running");
    f.terminal();
    await f.start(true);
    await f.supervisor.forwardCommand(request).catch(() => {});
    expect(f.attempts[1]!.stops).toHaveLength(0);
  });

  it("allows a legacy generation-less first stop but fails closed after resume", async () => {
    const f = fixture();
    await f.start();
    const request = { op: "cycle.stop" as const, folderId: FOLDER, params: { cycle: CYCLE, stopMode: "graceful" } };
    await f.supervisor.forwardCommand(request);
    expect(f.attempts[0]!.stops).toHaveLength(1);
    f.terminal();
    await f.start(true);
    const result = await f.supervisor.forwardCommand(request).catch(error => error);
    expect(f.attempts[1]!.stops).toHaveLength(0);
    expect(result).toMatchObject({ code: "stale_generation" });
  });

  it("fails closed for a missing or old generation after retained-checkpoint resume in a new host", async () => {
    const f = fixture();
    const first = await f.start();
    f.terminal();
    const restarted = f.createSupervisor();
    const second = await f.start(true, restarted);
    for (const expectedGeneration of [undefined, first.frames[0]!.generation, null, 1]) {
      await restarted.forwardCommand({ op: "cycle.stop", folderId: FOLDER, params: {
        cycle: CYCLE, stopMode: "graceful", expectedGeneration,
      } }).catch(() => {});
    }
    expect(f.attempts[1]!.stops).toHaveLength(0);
    await restarted.forwardCommand({ op: "cycle.stop", folderId: FOLDER, params: {
      cycle: CYCLE, stopMode: "graceful", expectedGeneration: second.frames[0]!.generation,
    } });
    expect(f.attempts[1]!.stops).toHaveLength(1);
  });

  it("binds a pending host stream.stop to its old start handshake, not a resumed attempt", async () => {
    const reply = deferred<RpcReply>();
    const f = fixture(reply.promise);
    const store = new ShellStore(join(f.root, "shell.json"));
    const folderId = store.addFolder(f.workspace, "work").id;
    const bridge = new LocalFolderBridge({ cli: "sqwidix", sessionDir: f.sessionDir, store,
      ownerApiBase: "https://owner.invalid", picker: { selectDirectory: async () => null }, sidecarFactory: f.sidecarFactory });
    expect((await bridge.rpc({ type: "invoke", op: "cycle.grant", folderId, params: launch })).ok).toBe(true);
    const started = await bridge.rpc({ type: "stream.start", op: "cycle.start", folderId, params: { ...launch, cycle: CYCLE } });
    if (!started.ok) throw new Error("start failed");
    const streamId = (started.data as { streamId: string }).streamId;
    const pending = bridge.rpc({ type: "stream.stop", streamId });
    f.terminal();
    await f.start(true, bridge.supervisor, folderId);
    reply.resolve({ v: 1, id: "old-start", cmd: "start", ok: true, result: { session: "same-session" } });
    await pending;
    expect(f.attempts[1]!.stops).toHaveLength(0);
    expect((await bridge.rpc({ type: "stream.stop", streamId })).ok).toBe(true);
    expect(f.attempts[1]!.stops).toHaveLength(0);
  });

  it("accepts only a valid additive expectedGeneration at the IPC boundary", () => {
    const request = { type: "invoke", op: "cycle.stop", folderId: FOLDER,
      params: { cycle: CYCLE, stopMode: "graceful", expectedGeneration: "00000000-0000-4000-8000-000000000002" } };
    expect(parseRequest(request)).toMatchObject(request);
    for (const value of [null, "", 1, "not-a-generation"]) {
      expect(() => parseRequest({ ...request, params: { ...request.params, expectedGeneration: value } })).toThrow();
    }
  });
});
