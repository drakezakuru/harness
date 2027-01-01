import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, expect, it } from "vitest";
import { CycleSupervisor } from "../src/main/cycle/supervisor";
import { GrantLedger } from "../src/main/cycle/grants";
import type { SidecarCallbacks, SidecarLike } from "../src/main/cycle/sidecar-process";

const roots: string[] = [];
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }); });
async function fixture() {
  const root = mkdtempSync(join(tmpdir(), "sq-window-lifetime-"));
  roots.push(root);
  const workspace = join(root, "project");
  mkdirSync(workspace);
  const attempts: Array<{ cb: SidecarCallbacks; commands: string[]; release: () => void }> = [];
  const host = new CycleSupervisor({ cli: "sqwidix", sessionDir: join(root, "state"), grants: new GrantLedger(),
    configForFolder: () => "fixture.toml", sidecarFactory: (_cli, _argv, _cwd, cb): SidecarLike => {
      let release!: () => void;
      const closed = new Promise<void>(done => { release = () => { cb.onExit(0, null); done(); }; });
      const attempt = { cb, commands: [] as string[], release };
      attempts.push(attempt);
      return { async sendCommand(cmd) { attempt.commands.push(String(cmd.cmd)); return { v: 1, id: "reply", cmd: String(cmd.cmd), ok: true, result: { session: "same-session" } }; },
        async stop() {}, async forceKill() { release(); }, waitForClose: () => closed };
    } });
  const launch = { text: "S fixture", approval: "careful", phase: "build" };
  const start = async (resume = false) => {
    host.grantCycle({ folderId: "folder", folderPath: workspace, params: launch });
    return host.startCycle({ folderId: "folder", folderPath: workspace, params: { ...launch, cycle: "c-window", resume } });
  };
  await start();
  const terminal = () => {
    attempts[0]!.cb.onEvent({ event: "checkpoint", seq: 2, step: 1, session: "same-session", durable: true, path: "checkpoint.json" });
    attempts[0]!.cb.onEvent({ event: "finished", seq: 3, step: 2, partial: false, stop_reason: "finish", summary: "Done" });
  };
  return { host, attempts, start, terminal };
}

it("P017 closes a terminal executor without findings, retaining its readable result", async () => {
  const f = await fixture();
  f.terminal();
  try {
    await expect.poll(() => f.attempts[0]!.commands.includes("shutdown")).toBe(true);
    expect(f.host.hasBackgroundWork()).toBe(false);
    expect(f.host.status({ params: { cycle: "c-window" } }).frames[0]).toMatchObject({ summary: "Done", state: "completed" });
  } finally { f.attempts[0]!.release(); await f.host.shutdown(); }
});

it("P017 keeps Resume owned while the previous terminal executor is closing", async () => {
  const f = await fixture();
  f.terminal();
  const resumed = f.start(true);
  await Promise.resolve();
  const duringClose = f.host.hasBackgroundWork();
  f.attempts[0]!.release();
  await resumed;
  try { expect(duringClose).toBe(true); expect(f.attempts).toHaveLength(2); }
  finally { f.attempts[1]!.release(); await f.host.shutdown(); }
});

it("P017 retains a terminal executor while its findings still support owner triage", async () => {
  const f = await fixture();
  f.attempts[0]!.cb.onEvent({ event: "findings", seq: 1, findings: [{ finding_id: "one", status: "open" }] });
  f.terminal();
  expect(f.attempts[0]!.commands).toEqual(["start"]);
  f.attempts[0]!.release();
  await f.host.shutdown();
});
