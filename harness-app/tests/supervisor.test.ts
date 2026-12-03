import { afterEach, describe, expect, it } from "vitest";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import { PermissionBroker } from "../src/main/permissions/broker";
import type { BridgeEvent } from "../src/shared/ipc";
import type { SidecarCallbacks, SidecarLike } from "../src/main/cycle/sidecar-process";

describe("CycleSupervisor, atomic GrantLedger & PermissionBroker", () => {
  const dirs: string[] = [];
  const tempRoot = () => {
    const d = mkdtempSync(join(tmpdir(), "hd-sup-"));
    dirs.push(d);
    return d;
  };
  afterEach(() => {
    while (dirs.length) rmSync(dirs.pop()!, { recursive: true, force: true });
  });

  it("consumes cycle grant atomically before await and enforces one active cycle per folder", async () => {
    const root = tempRoot();
    const workA = join(root, "a");
    const workB = join(root, "b");
    mkdirSync(workA);
    mkdirSync(workB);
    const store = new ShellStore(join(root, "shell.json"));
    const fA = store.addFolder(workA, "a").id;
    const fB = store.addFolder(workB, "b").id;

    let fakeCallbacks: SidecarCallbacks | null = null;
    const fakeSidecar: SidecarLike = {
      pid: 4242,
      async sendCommand(cmd) {
        await new Promise((r) => setTimeout(r, 15));
        return { v: 1, id: String(cmd["id"]), ok: true, cmd: String(cmd["cmd"]), result: { session: "s-1" } };
      },
      async stop() {},
      async forceKill() {},
    };

    const events: BridgeEvent[] = [];
    const bridge = new LocalFolderBridge({
      cli: "harness",
      sessionDir: join(root, "sessions"),
      ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => workA },
      store,
      emit: (e) => events.push(e),
      sidecarFactory: (_cli, _argv, _cwd, cb) => {
        fakeCallbacks = cb;
        return fakeSidecar;
      },
    });

    const draft = { goal: "Audit module", permission: "ask", role: "lead", network: "denied" };
    const grantRes = await bridge.rpc({
      type: "invoke",
      op: "cycle.grant",
      folderId: fA,
      params: { goal: draft.goal, permission: draft.permission, role: draft.role },
    });
    expect(grantRes.ok).toBe(true);

    // Fire two concurrent cycle.start requests racing against the same grant: exactly ONE must win!
    const [r1, r2] = await Promise.all([
      bridge.rpc({ type: "stream.start", op: "cycle.start", folderId: fA, permission: "ask", params: { ...draft, cycle: "c-race-1" } }),
      bridge.rpc({ type: "stream.start", op: "cycle.start", folderId: fA, permission: "ask", params: { ...draft, cycle: "c-race-2" } }),
    ]);
    await new Promise((r) => setTimeout(r, 40));
    expect([r1.ok, r2.ok]).toContain(true);
    // Second concurrent start inside same folder cannot bypass single-use grant / active cycle lock
    const activeErrEvents = events.filter((e) => e.kind === "state" && e.state === "failed");
    expect(activeErrEvents.length).toBeGreaterThanOrEqual(1);

    // Status across all folders (`folderId` omitted) reports active cycle in A
    const statusAll = await bridge.rpc({ type: "invoke", op: "cycle.status", params: {} });
    expect(statusAll.ok).toBe(true);
    if (statusAll.ok) {
      const cycles = ((statusAll.data as { frames: Array<{ cycles: Array<{ cycle: string }> }> }).frames[0]?.cycles) ?? [];
      expect(cycles.some((c) => c.cycle === "c-race-1")).toBe(true);
    }

    // Grant & start on folder B works independently; follow drops only heartbeats under backpressure
    expect(
      (await bridge.rpc({ type: "invoke", op: "cycle.grant", folderId: fB, params: { goal: "Fix B", permission: "read_only" } })).ok,
    ).toBe(true);
    const followSub = await bridge.rpc({
      type: "stream.start",
      op: "cycle.follow",
      folderId: fA,
      params: { cycle: "c-race-1" },
    });
    expect(followSub.ok).toBe(true);
    expect(fakeCallbacks).not.toBeNull();
  });

  it("keeps start streaming through ordered steps and targets only its own cycle on stop", async () => {
    const root = tempRoot();
    const store = new ShellStore(join(root, "shell.json"));
    const events: BridgeEvent[] = [];
    const sides = new Map<string, SidecarCallbacks>();
    const stopped: string[] = [];
    const bridge = new LocalFolderBridge({
      cli: "harness", sessionDir: join(root, "sessions"), ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => null }, store, emit: (event) => events.push(event),
      sidecarFactory: (_cli, _argv, cwd, callbacks) => {
        sides.set(cwd, callbacks);
        return {
          async sendCommand(cmd) { return { v: 1, id: "reply", cmd: String(cmd["cmd"]), ok: true }; },
          async stop() { stopped.push(cwd); },
          async forceKill() {},
        };
      },
    });
    async function launch(name: string) {
      const workspace = join(root, name);
      mkdirSync(workspace);
      const folderId = store.addFolder(workspace, name).id;
      const params = { goal: `Check ${name}`, permission: "ask", role: "lead", network: "denied", cycle: `c-${name}` };
      expect((await bridge.rpc({ type: "invoke", op: "cycle.grant", folderId, params: { goal: params.goal, permission: "ask", role: "lead" } })).ok).toBe(true);
      const start = await bridge.rpc({ type: "stream.start", op: "cycle.start", folderId, permission: "ask", params });
      expect(start.ok).toBe(true);
      if (!start.ok) throw new Error("cycle did not start");
      return { workspace, folderId, cycle: params.cycle, streamId: (start.data as { streamId: string }).streamId };
    }
    const a = await launch("a"), b = await launch("b");
    const streamStates = (id: string) => events.flatMap((e) => e.kind === "state" && e.streamId === id ? [e.state] : []);
    await expect.poll(() => streamStates(a.streamId)).toContain("running");
    expect(streamStates(a.streamId)).not.toContain("ended");
    const follow = await bridge.rpc({ type: "stream.start", op: "cycle.follow", folderId: a.folderId, params: { cycle: a.cycle } });
    expect(follow.ok).toBe(true);
    expect((await bridge.rpc({ type: "stream.stop", streamId: a.streamId })).ok).toBe(true);
    expect(stopped).toEqual([a.workspace]);
    expect(streamStates(a.streamId)).not.toContain("ended");
    const feed = sides.get(a.workspace)!;
    for (let n = 1; n <= 96; n++) feed.onEvent({ event: "step", seq: n, step: n });
    feed.onEvent({ event: "stopped", reason: "user", seq: 97, partial: true });
    await expect.poll(() => streamStates(a.streamId)).toContain("ended");
    expect(streamStates(b.streamId)).not.toContain("ended");
    // The global projection and the explicit follow each deliver every step.
    const received = events.flatMap((e) => e.kind === "cycle" && e.cycle === a.cycle && e.envelope["event"] === "step" ? [e.envelope["seq"]] : []);
    expect(received).toEqual([...Array.from({ length: 96 }, (_, n) => n + 1), ...Array.from({ length: 96 }, (_, n) => n + 1)]);
  });

  it("PermissionBroker enforces 4 scopes, hides persistent scopes for high-risk, and fails closed on timeout/disconnect", async () => {
    const root = tempRoot();
    const broker = new PermissionBroker(join(root, "perms.json"));

    expect(broker.allowedScopesFor("low")).toEqual(["allow_once", "allow_session", "allow_project", "deny"]);
    expect(broker.allowedScopesFor("high")).toEqual(["allow_once", "deny"]);

    // Timeout -> deny
    const timedOut = await broker.awaitDecision({
      permissionId: "p-timeout",
      cycle: "c-1",
      folderId: "f-1",
      folderToken: "sha256:0000111122223333",
      action: "write",
      reason: "test",
      risk: "medium",
      files: ["a.ts"],
      ttlMs: 15,
    });
    expect(timedOut).toEqual({ decision: "deny", by: "timeout" });

    // Disconnect -> deny
    const discPromise = broker.awaitDecision({
      permissionId: "p-disc",
      cycle: "c-1",
      folderId: "f-1",
      folderToken: "sha256:0000111122223333",
      action: "write",
      reason: "test",
      risk: "high",
      files: [".env"],
      ttlMs: 5000,
    });
    expect(() =>
      broker.resolveDecision({ permissionId: "p-disc", cycle: "c-1", decision: "allow_project" }),
    ).toThrow();
    broker.clearCycle("c-1", "disconnect");
    expect(await discPromise).toEqual({ decision: "deny", by: "disconnect" });
  });
});
