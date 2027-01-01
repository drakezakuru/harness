import { afterEach, describe, expect, it } from "vitest";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { CycleSupervisor } from "../src/main/cycle/supervisor";
import { GrantLedger } from "../src/main/cycle/grants";
import type { SidecarCallbacks, SidecarLike } from "../src/main/cycle/sidecar-process";
import type { BridgeEvent } from "../src/shared/ipc";

const roots: string[] = [];
afterEach(() => { for (const dir of roots.splice(0)) rmSync(dir, { recursive: true, force: true }); });

async function fixture() {
  const root = mkdtempSync(join(tmpdir(), "sq-event-order-"));
  roots.push(root);
  const workspace = join(root, "project");
  mkdirSync(workspace);
  let callbacks!: SidecarCallbacks;
  const commands: string[] = [], events: BridgeEvent[] = [];
  let statusSeq = 3, statusFails = false;
  let statusFields: Record<string, unknown> = {};
  let remainingGap = false;
  const sidecar: SidecarLike = {
    async sendCommand(cmd) {
      const name = String(cmd.cmd);
      commands.push(name);
      if (name === "status" && statusFails) throw new Error("synthetic status unavailable");
      return { v: 1, id: "fixture", cmd: name, ok: true, result: name === "status" ? {
        cycle: "c-order", session: "s-order", state: "waiting_user", last_seq: statusSeq, step: 1,
        pending_questions: [{ question_id: "current", text: "Current question", options: [], step: 1 }],
        ...statusFields,
      } : { session: "s-order" } };
    },
    async stop() {}, async forceKill() {},
    recoverSequence: () => remainingGap,
    hasSequenceGap: () => remainingGap,
  };
  const supervisor = new CycleSupervisor({
    cli: "sqwidix", sessionDir: join(root, "state"), configForFolder: () => "fixture.toml",
    grants: new GrantLedger(), emit: e => events.push(e),
    sidecarFactory: (_cli, _argv, _cwd, cb) => { callbacks = cb; return sidecar; },
  });
  const launch = { text: "Inspect local project", approval: "careful", phase: "build" };
  supervisor.grantCycle({ folderId: "folder", folderPath: workspace, params: launch });
  await supervisor.startCycle({ folderId: "folder", folderPath: workspace, params: { ...launch, cycle: "c-order" } });
  callbacks.onEvent({ event: "cycle.started", event_id: "first", seq: 1, cycle: "c-order", session: "s-order" });
  return { supervisor, commands, events, get callbacks() { return callbacks; },
    setStatusSeq: (seq: number) => { statusSeq = seq; },
    setStatusFields: (fields: Record<string, unknown>) => { statusFields = fields; },
    failStatus: (fail: boolean) => { statusFails = fail; },
    setRemainingGap: (gap: boolean) => { remainingGap = gap; }, workspace,
  };
}

describe("P014 read-only snapshot recovery", () => {
  it("P020 keeps a foreground decision pending when a background question is answered", async () => {
    const f = await fixture();
    f.callbacks.onEvent({ event: "question", seq: 2, question_id: "background", text: "Later choice", background: true });
    f.callbacks.onEvent({ event: "question", seq: 3, question_id: "foreground", text: "Blocking choice" });
    f.callbacks.onEvent({ event: "question.answered", seq: 4, question_id: "background", answer: "accepted", by: "owner", background: true });
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ state: "waiting_user", pending_questions: [{ question_id: "foreground" }] }]);
  });

  it("P017 closes an executor whose missed terminal arrives through a verified snapshot", async () => {
    const f = await fixture();
    f.setStatusFields({ state: "completed", partial: false, pending_questions: [], findings: null,
      summary: "Finished while detached", stop_reason: "finish" });
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.commands.filter(c => c === "shutdown").length).toBe(1);
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ state: "completed", summary: "Finished while detached", stop_reason: "finish" }]);
    expect(f.commands.filter(c => c === "start")).toHaveLength(1);
  });

  it("refreshes once after a sequence gap without starting another cycle", async () => {
    const f = await fixture();
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.commands.filter(c => c === "status").length).toBe(1);
    const snapshots = f.events.filter(e => e.kind === "cycleSnapshot");
    expect(snapshots).toHaveLength(1);
    expect(snapshots[0]).toMatchObject({ cycle: "c-order", folderId: "folder", snapshot: {
      state: "waiting_user", last_seq: 3, session: "s-order", pending_questions: [{ question_id: "current" }],
    } });
    expect(f.commands.filter(c => c === "start")).toHaveLength(1);
    const status = f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} });
    expect(status.frames[0]!.cycles).toMatchObject([{ cycle: "c-order", last_seq: 3, pending_questions: [{ question_id: "current" }] }]);
  });

  it("retries a failed gap snapshot on the existing status call", async () => {
    const f = await fixture();
    f.failStatus(true);
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "protocol" && e.message.includes("recovery unavailable")).length).toBe(1);
    f.failStatus(false);
    await f.supervisor.recoverStatus({ folderId: "folder", params: {} });
    const status = f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} });
    expect(status.frames[0]!.cycles).toMatchObject([{ last_seq: 3, state: "waiting_user" }]);
    expect(f.commands.filter(c => c === "status")).toHaveLength(2);
    expect(f.commands.filter(c => c === "start")).toHaveLength(1);
  });

  it.each([
    { cycle: "foreign" }, { last_seq: 1.5 }, { session: "" }, { pending_questions: [{ text: "missing id" }] },
  ])("does not project an invalid status snapshot: %j", async fields => {
    const f = await fixture();
    f.setStatusFields(fields);
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "protocol" && e.message.includes("recovery unavailable")).length).toBe(1);
    expect(f.events.filter(e => e.kind === "cycleSnapshot")).toHaveLength(0);
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} })).toMatchObject({
      frames: [{ cycles: [{ last_seq: 1, state: "running" }] }],
    });
  });

  it("restores a missing permission request only for a fresh explicit owner answer", async () => {
    const f = await fixture();
    const request = { permission_id: "missing-permission", action: "write note.txt", reason: "owner decision",
      risk: "high", files: ["note.txt"], expires_at: new Date(Date.now() + 60_000).toISOString() };
    f.setStatusFields({ state: "waiting_permission", pending_questions: [], pending_permission: request });
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "cycleSnapshot").length).toBe(1);
    const snapshot = f.events.find(e => e.kind === "cycleSnapshot");
    expect(snapshot).toMatchObject({ snapshot: { pending_permission: request } });
    expect(f.commands.filter(c => c === "permission")).toHaveLength(0);
    const reply = await f.supervisor.forwardCommand({ op: "cycle.permission", folderId: "folder",
      params: { cycle: "c-order", permissionId: "missing-permission", decision: "allow_once" } });
    expect(reply.ok).toBe(true);
    await expect.poll(() => f.commands.filter(c => c === "permission").length).toBe(1);
    f.supervisor.permissions.clearCycle("c-order");
  });

  it("drops a permission that the authoritative snapshot no longer considers pending", async () => {
    const f = await fixture();
    f.callbacks.onEvent({ event: "permission.request", event_id: "permission", seq: 2,
      permission_id: "old-permission", action: "write note.txt", risk: "high" });
    expect(f.supervisor.permissions.listPending("c-order")).toHaveLength(1);
    f.setStatusFields({ state: "running", pending_questions: [], pending_permission: null });
    f.callbacks.onProtocolError("unexpected seq 4 after 2");
    await expect.poll(() => f.events.filter(e => e.kind === "cycleSnapshot").length).toBe(1);
    try {
      expect(f.events.find(e => e.kind === "cycleSnapshot")).toMatchObject({ snapshot: { pending_permission: null } });
      await expect(f.supervisor.forwardCommand({ op: "cycle.permission", folderId: "folder", params: {
        cycle: "c-order", permissionId: "old-permission", decision: "allow_once",
      } })).rejects.toMatchObject({ code: "permission_not_found" });
      expect(f.commands.filter(c => c === "permission")).toHaveLength(0);
    } finally { f.supervisor.permissions.clearCycle("c-order"); }
  });

  it("ignores an older snapshot when the missing tail has already arrived", async () => {
    const f = await fixture();
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    f.callbacks.onEvent({ event: "step", event_id: "second", seq: 2 });
    f.callbacks.onEvent({ event: "question", event_id: "third", seq: 3, question_id: "current", text: "Current" });
    f.callbacks.onEvent({ event: "question.answered", event_id: "fourth", seq: 4, question_id: "current", by: "owner", answer: "yes" });
    f.callbacks.onEvent({ event: "finished", event_id: "fifth", seq: 5, partial: false, stop_reason: "finish", summary: "Finished" });
    await expect.poll(() => f.commands.filter(c => c === "status").length).toBe(1);
    await Promise.resolve();
    await expect(f.supervisor.recoverStatus({ folderId: "folder", params: {} })).resolves.toBeUndefined();
    expect(f.commands.filter(c => c === "status")).toHaveLength(1);
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ last_seq: 5, state: "completed", pending_questions: [] }]);
  });

  it("keeps a residual gap pending until the next existing status retry", async () => {
    const f = await fixture();
    f.setRemainingGap(true);
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "cycleSnapshot").length).toBe(1);
    await expect(f.supervisor.recoverStatus({ folderId: "folder", params: {} })).rejects.toMatchObject({ code: "sidecar_unavailable" });
    f.setRemainingGap(false);
    f.setStatusSeq(5);
    await f.supervisor.recoverStatus({ folderId: "folder", params: {} });
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ last_seq: 5 }]);
    expect(f.commands.filter(c => c === "start")).toHaveLength(1);
  });

  it("keeps a newer gap pending when an older status loses the race", async () => {
    const f = await fixture();
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    f.callbacks.onEvent({ event: "step", event_id: "second", seq: 2 });
    f.callbacks.onEvent({ event: "step", event_id: "third", seq: 3 });
    f.callbacks.onEvent({ event: "step", event_id: "fourth", seq: 4 });
    f.setRemainingGap(true);
    f.callbacks.onProtocolError("unexpected seq gap after 4");
    await expect.poll(() => f.commands.filter(c => c === "status").length).toBe(1);
    await Promise.resolve();
    await expect(f.supervisor.recoverStatus({ folderId: "folder", params: {} })).rejects.toMatchObject({ code: "sidecar_unavailable" });
    f.setRemainingGap(false);
    f.setStatusSeq(6);
    await f.supervisor.recoverStatus({ folderId: "folder", params: {} });
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ last_seq: 6 }]);
  });

  it("returns the terminal local snapshot after the recovering sidecar closes", async () => {
    const f = await fixture();
    f.failStatus(true);
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "protocol" && e.message.includes("recovery unavailable")).length).toBe(1);
    f.callbacks.onExit(1, null);
    await expect(f.supervisor.recoverStatus({ folderId: "folder", params: {} })).resolves.toBeUndefined();
    expect(f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} }).frames[0]!.cycles)
      .toMatchObject([{ state: "crashed", pending_questions: [] }]);
  });

  it("accepts the current sidecar's session switch that was inside the missing tail", async () => {
    const f = await fixture();
    f.setStatusFields({ session: "s-order-exec" });
    f.callbacks.onProtocolError("unexpected seq 3 after 1");
    await expect.poll(() => f.events.filter(e => e.kind === "cycleSnapshot").length).toBe(1);
    expect(f.events.find(e => e.kind === "cycleSnapshot")).toMatchObject({ snapshot: { session: "s-order-exec", last_seq: 3 } });
  });

  it("does not let an old attempt mutate or close a resumed run", async () => {
    const f = await fixture();
    const old = f.callbacks;
    old.onEvent({ event: "checkpoint", seq: 2, step: 1, path: "checkpoint.json", durable: true });
    old.onEvent({ event: "stopped", seq: 3, reason: "user", partial: true });
    old.onExit(0, null);
    const launch = { text: "Inspect local project", approval: "careful", phase: "build" };
    f.supervisor.grantCycle({ folderId: "folder", folderPath: f.workspace, params: launch });
    await f.supervisor.startCycle({ folderId: "folder", folderPath: f.workspace, params: { ...launch, cycle: "c-order", resume: true } });
    const before = f.events.length;
    old.onEvent({ event: "finished", seq: 90, partial: false, stop_reason: "finish" });
    old.onProtocolError("unexpected seq 91 after 3");
    old.onExit(0, null);
    await Promise.resolve();
    expect(f.events).toHaveLength(before);
    const status = f.supervisor.status({ folderId: "folder", folderPath: f.workspace, params: {} });
    expect(status.frames[0]!.cycles).toMatchObject([{ state: "running", last_seq: 0, session: "s-order" }]);
    expect(f.commands.filter(c => c === "status")).toHaveLength(0);
  });
});
