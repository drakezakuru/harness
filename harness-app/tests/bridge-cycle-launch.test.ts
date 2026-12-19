// W046-05 (Z3): contract 4 `cycle.start({text, approval, phase, budget, model, project})` without the launch form.
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import type { SidecarLike } from "../src/main/cycle/sidecar-process";
import { ShellStore } from "../src/main/store";
import { contract, ContractError } from "../src/shared/contract";
import { normalizeLaunchParams, permissionForLaunch } from "../src/shared/cycle-launch";
import { parseRequest, type BridgeEvent } from "../src/shared/ipc";
import { launchParams } from "../src/renderer/api/cycle";

const FOLDER = "00000000-0000-4000-8000-000000000001";
const start = (params: Record<string, unknown>, extra: Record<string, unknown> = {}) =>
  ({ type: "stream.start", op: "cycle.start", folderId: FOLDER, params, ...extra });

function codeOf(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    if (err instanceof ContractError) return err.code;
    throw err;
  }
  return "accepted";
}

describe("cycle.start contract 4 at the IPC boundary", () => {
  it("declares only text/approval/phase (+ budget/model/cycle/resume) and no permission field", () => {
    for (const op of ["cycle.grant", "cycle.start"] as const) {
      const spec = contract.operations[op]!;
      expect(spec.params).toEqual(["text", "approval", "phase"]);
      expect(spec.permission).toBeUndefined();
      for (const old of ["goal", "role", "presetCycle", "preset", "permission", "network", "deadlineMinutes", "planBeforeEdit", "limitsJson"]) {
        expect([...(spec.params ?? []), ...(spec.optionalParams ?? [])]).not.toContain(old);
      }
    }
    expect(contract.params["approval"]).toEqual(["careful", "smart", "ultra", "always"]);
    expect(contract.params["phase"]).toEqual(["plan", "build"]);
  });

  it("accepts the chat-first launch and a long message as the goal", () => {
    const text = "Проверь ".repeat(1000); // 15000 bytes > 4000: the per-op rule allows the 20000-byte goal
    expect(parseRequest(start({ text, approval: "smart", phase: "build", budget: { seconds: 1800 }, model: "qwen3-coder" })))
      .toMatchObject({ type: "stream.start", op: "cycle.start", folderId: FOLDER });
    expect(parseRequest({ type: "invoke", op: "cycle.grant", folderId: FOLDER, params: { text: "x", approval: "always", phase: "plan", budget: { steps: 200 } } }))
      .toMatchObject({ op: "cycle.grant" });
    expect(codeOf(() => parseRequest(start({ text: "x".repeat(20_001), approval: "careful", phase: "build" })))).toBe("invalid_param");
  });

  it("refuses old form fields, never, token budgets and a renderer-sent permission", () => {
    const ok = { text: "hi", approval: "careful", phase: "build" };
    for (const field of ["goal", "role", "preset", "presetCycle", "permission", "network", "deadlineMinutes", "planBeforeEdit", "limitsJson"]) {
      expect(codeOf(() => parseRequest(start({ ...ok, [field]: "x" }))), field).toBe("unexpected_param");
    }
    expect(codeOf(() => parseRequest(start({ ...ok, approval: "never" })))).toBe("unknown_permission");
    expect(codeOf(() => parseRequest(start({ ...ok, approval: "ask" })))).toBe("unknown_permission");
    expect(codeOf(() => parseRequest(start({ ...ok, phase: "act" })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start({ ...ok, budget: { tokens: 1000 } })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start({ ...ok, budget: { minutes: 30 } })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start({ ...ok, budget: { steps: 1.5 } })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start({ ...ok, budget: { seconds: 86_401 } })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start({ ...ok, model: "--exec" })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(start(ok, { permission: "full" })))).toBe("invalid_request");
    expect(codeOf(() => parseRequest(start({ approval: "careful", phase: "build" })))).toBe("invalid_param");
  });

  it("derives the sidecar permission from the access mode (never from the renderer; the phase does not lower it)", () => {
    // Owner decision 2026-12-19: approve → implementation. A plan launch needs `plan.approve`, which the
    // protocol refuses in read_only; the sidecar keeps the plan run itself read-only until approval.
    for (const phase of ["plan", "build"] as const) {
      expect(permissionForLaunch({ approval: "careful", phase })).toBe("ask");
      expect(permissionForLaunch({ approval: "smart", phase })).toBe("ask");
      expect(permissionForLaunch({ approval: "always", phase })).toBe("ask");
      expect(permissionForLaunch({ approval: "ultra", phase })).toBe("full");
    }
    expect(normalizeLaunchParams({ text: "  go  ", approval: "smart", phase: "build", model: "inherit" }))
      .toEqual({ text: "go", approval: "smart", phase: "build", budget: {} });
    expect(launchParams({ text: "go", approval: "ultra", phase: "build", budget: {}, project: FOLDER }))
      .toEqual({ text: "go", approval: "ultra", phase: "build" });
  });
});

describe("cycle.start contract 4 through the bridge and supervisor", () => {
  const dirs: string[] = [];
  afterEach(() => {
    while (dirs.length) rmSync(dirs.pop()!, { recursive: true, force: true });
  });

  function setup() {
    const root = mkdtempSync(join(tmpdir(), "hd-launch-"));
    dirs.push(root);
    const work = join(root, "work");
    mkdirSync(work);
    const store = new ShellStore(join(root, "shell.json"));
    const folderId = store.addFolder(work, "work").id;
    const sent: Array<Record<string, unknown>> = [];
    const spawned: Array<readonly string[]> = [];
    const events: BridgeEvent[] = [];
    const sidecar: SidecarLike = {
      async sendCommand(cmd) {
        sent.push(cmd);
        return { v: 1, id: String(cmd["id"] ?? "x"), ok: true, cmd: String(cmd["cmd"]), result: { session: "s-1" } };
      },
      async stop() {},
      async forceKill() {},
    };
    const bridge = new LocalFolderBridge({
      cli: "harness", sessionDir: join(root, "sessions"), ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => null }, store, emit: (e) => events.push(e),
      sidecarFactory: (_cli, argv) => {
        spawned.push(argv);
        return sidecar;
      },
    });
    return { root, work, folderId, bridge, sent, spawned, events };
  }

  async function launch(ctx: ReturnType<typeof setup>, params: Record<string, unknown>, cycle: string) {
    const grant = await ctx.bridge.rpc({ type: "invoke", op: "cycle.grant", folderId: ctx.folderId, params });
    expect(grant.ok).toBe(true);
    const res = await ctx.bridge.rpc({ type: "stream.start", op: "cycle.start", folderId: ctx.folderId, params: { ...params, cycle } });
    expect(res.ok).toBe(true);
    await expect.poll(() => ctx.sent.some((c) => c["cmd"] === "start" && c["cycle"] === cycle)).toBe(true);
    return ctx.sent.find((c) => c["cmd"] === "start" && c["cycle"] === cycle)!;
  }

  it("sends the message as goal, budget as limits (A20), phase as mode and a derived permission", async () => {
    const ctx = setup();
    const cmd = await launch(ctx, { text: "Перенеси закладки в пресеты", approval: "smart", phase: "build", budget: { seconds: 1800, steps: 200 } }, "c-build");
    expect(cmd).toMatchObject({
      cmd: "start", goal: "Перенеси закладки в пресеты", role: "lead", permission: "ask", engine_approval: "smart", network: "denied",
      deadline: { kind: "until_stop" }, mode: "build", plan_before_edit: false, limits: { seconds: 1800, steps: 200 },
      workspace: ctx.work, resume: false,
    });
    expect(Object.keys(cmd["limits"] as object).sort()).toEqual(["seconds", "steps"]);
    const status = await ctx.bridge.rpc({ type: "invoke", op: "cycle.status", folderId: ctx.folderId, params: {} });
    expect(status.ok).toBe(true);
    const row = ((status as { data: { frames: Array<{ cycles: Array<Record<string, unknown>> }> } }).data.frames[0]!.cycles)[0]!;
    expect(row).toMatchObject({ cycle: "c-build", approval: "smart", phase: "build", budget: { seconds: 1800, steps: 200 }, goal: "Перенеси закладки в пресеты" });
  });

  it("plan phase keeps the access-mode permission and plans carefully; ultra runs full; model overrides only this folder config", async () => {
    // Owner decision 2026-12-19 (approve → implementation): the permission is the one the owner picked, so the
    // sidecar can accept `plan.approve`; the plan run itself stays read-only (`mode: plan`, careful engine).
    const plan = setup();
    const planCmd = await launch(plan, { text: "Только план", approval: "ultra", phase: "plan" }, "c-plan");
    // The start command carries the owner's access mode as is; the sidecar keeps the plan run itself
    // read-only and careful until approval, then the build run continues with this mode.
    expect(planCmd).toMatchObject({ permission: "full", engine_approval: "ultra", mode: "plan", plan_before_edit: false });
    expect(planCmd).not.toHaveProperty("limits");

    const carefulPlan = setup();
    const carefulPlanCmd = await launch(carefulPlan, { text: "Только план", approval: "careful", phase: "plan" }, "c-plan-careful");
    expect(carefulPlanCmd).toMatchObject({ permission: "ask", engine_approval: "careful", mode: "plan" });

    const smartPlan = setup();
    const smartPlanCmd = await launch(smartPlan, { text: "Только план", approval: "smart", phase: "plan" }, "c-plan-smart");
    expect(smartPlanCmd).toMatchObject({ permission: "ask", engine_approval: "smart", mode: "plan" });

    const ultra = setup();
    const ultraCmd = await launch(ultra, { text: "Полный доступ", approval: "ultra", phase: "build", model: "local/qwen3-coder" }, "c-ultra");
    expect(ultraCmd).toMatchObject({ permission: "full", engine_approval: "ultra", mode: "build" });

    // smart and always stay distinct for the engine (the sidecar permission is `ask` for both).
    const always = setup();
    const alwaysCmd = await launch(always, { text: "Спрашивай всегда", approval: "always", phase: "build" }, "c-always");
    expect(alwaysCmd).toMatchObject({ permission: "ask", engine_approval: "always", mode: "build" });
    const config = readFileSync(join(ultra.root, "sessions", "folders", `${ultra.folderId}.toml`), "utf8");
    expect(config).toContain('model = "local/qwen3-coder"');
    expect(ultra.spawned[0]).toContain("--cycle-profile");
  });

  it("a grant is bound to the exact launch: changed budget or text is refused before spawn", async () => {
    const ctx = setup();
    const params = { text: "Audit", approval: "careful", phase: "build", budget: { seconds: 600 } };
    expect((await ctx.bridge.rpc({ type: "invoke", op: "cycle.grant", folderId: ctx.folderId, params })).ok).toBe(true);
    await ctx.bridge.rpc({ type: "stream.start", op: "cycle.start", folderId: ctx.folderId, params: { ...params, budget: { seconds: 1200 }, cycle: "c-stale" } });
    await expect.poll(() => ctx.events.some((e) => e.kind === "state" && e.state === "failed" && e.error?.code === "grant_stale")).toBe(true);
    expect(ctx.spawned).toEqual([]);
    // Without any grant the start is refused too.
    const fresh = setup();
    await fresh.bridge.rpc({ type: "stream.start", op: "cycle.start", folderId: fresh.folderId, params: { ...params, cycle: "c-none" } });
    await expect.poll(() => fresh.events.some((e) => e.kind === "state" && e.state === "failed" && e.error?.code === "grant_missing")).toBe(true);
    expect(fresh.spawned).toEqual([]);
  });
});
