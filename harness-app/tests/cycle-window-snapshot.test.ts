import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, expect, it } from "vitest";
import { CycleSupervisor } from "../src/main/cycle/supervisor";
import { GrantLedger } from "../src/main/cycle/grants";
import type { SidecarCallbacks, SidecarLike } from "../src/main/cycle/sidecar-process";
import { newRealRun, realCycleReducer } from "../src/renderer/cycle/reducer";

const roots: string[] = [];
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }); });

it.each([
  { event: "finished", stop_reason: "verification_failed", partial: true, summary: "Known failed check",
    limitations: "Review before retrying", evidence: [{ check_id: "unit", status: "real_fail", exit_code: 1, error_code: "test_failure" }],
    not_checked: ["network"], models_used: ["fixture-model"], effect: "applied", aborted: false },
  { event: "stopped", reason: "interrupt", partial: true, effect: "unknown", aborted: true, aborted_step: 3,
    models_used: ["fixture-model"] },
])("P017 fresh renderer preserves the public terminal snapshot: $event", async terminal => {
  const root = mkdtempSync(join(tmpdir(), "sq-window-snapshot-"));
  roots.push(root);
  const workspace = join(root, "project");
  mkdirSync(workspace);
  let callbacks!: SidecarCallbacks;
  const commands: string[] = [];
  const sidecar: SidecarLike = {
    async sendCommand(cmd) { commands.push(String(cmd.cmd)); return { v: 1, id: "reply", cmd: String(cmd.cmd), ok: true, result: { session: "same-session" } }; },
    async stop() {}, async forceKill() {},
  };
  const host = new CycleSupervisor({ cli: "sqwidix", sessionDir: join(root, "state"), grants: new GrantLedger(),
    configForFolder: () => "fixture.toml", sidecarFactory: (_cli, _argv, _cwd, cb) => { callbacks = cb; return sidecar; } });
  const launch = { text: "S fixture", approval: "careful", phase: "build", budget: { steps: 7, seconds: 120 } };
  host.grantCycle({ folderId: "folder", folderPath: workspace, params: launch });
  const started = await host.startCycle({ folderId: "folder", folderPath: workspace, params: { ...launch, cycle: "c-window" } });
  const generation = started.frames[0]!.generation;
  callbacks.onEvent({ event: "step", seq: 1, step: 1, session: "same-session", action: "read", phase: "completed", note: "calc.py: read ok" });
  callbacks.onEvent({ event: "checkpoint", seq: 2, step: 2, session: "same-session", durable: true, path: "checkpoint.json" });
  callbacks.onEvent({ ...terminal, seq: 3, step: 3 });
  const status = host.status({ folderId: "folder", folderPath: workspace, params: { cycle: "c-window" } }).frames[0]!;
  const restored = realCycleReducer([], { type: "statuses", rows: [status] })[0]!;
  const live = realCycleReducer([newRealRun("c-window", "folder")], { type: "event", cycle: "c-window", envelope: { ...terminal, seq: 2, step: 3 } })[0]!;
  for (const field of ["state", "partial", "stopReason", "effect", "aborted", "abortedStep", "summary", "limitations", "evidence", "notChecked", "modelsUsed"] as const) {
    expect(restored[field], field).toEqual(live[field]);
  }
  expect(restored.steps.map(step => step.note)).toContain("calc.py: read ok");
  expect(restored).toMatchObject({ cycle: "c-window", generation, session: "same-session", budget: { steps: 7, seconds: 120 } });
  expect(commands).toEqual(["start", "shutdown"]);
});
