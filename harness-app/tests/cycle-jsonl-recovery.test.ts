import { afterEach, describe, expect, it } from "vitest";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { CycleSupervisor } from "../src/main/cycle/supervisor";
import { GrantLedger } from "../src/main/cycle/grants";
import { SidecarProcess } from "../src/main/cycle/sidecar-process";
import type { BridgeEvent } from "../src/shared/ipc";

const roots: string[] = [];
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }); });

// A real JSONL child exercises the production parser/ordering/status path, no model or shell.
const fixture = String.raw`
const readline = require("node:readline");
let cycle, seq = 0;
const question = { question_id: "current", text: "Keep this result?", options: [], step: 1 };
function event(n, name, extra = {}) {
  seq = Math.max(seq, n);
  process.stdout.write(JSON.stringify({ v: 1, event: name, event_id: "ev-" + n, seq: n,
    cycle, session: "s-jsonl", ts: "2027-01-01T00:00:00Z", agent: "root", ...extra }) + "\n");
}
readline.createInterface({ input: process.stdin }).on("line", line => {
  const cmd = JSON.parse(line);
  let result = {};
  if (cmd.cmd === "start") {
    cycle = cmd.cycle;
    result = { cycle, session: "s-jsonl" };
    event(1, "cycle.started", { goal: "Inspect", permission: "ask" });
    event(3, "question", question);
    event(3, "question", question);
  } else if (cmd.cmd === "status") {
    result = { cycle, session: "s-jsonl", last_seq: seq, step: 1, state: "waiting_user",
      pending_questions: [question], pending_plan: null, pending_permission: null, partial: false };
  } else if (cmd.cmd === "answer") {
    event(4, "question.answered", { question_id: "current", answer: cmd.text, by: "owner" });
    event(5, "finished", { partial: false, stop_reason: "finish", summary: "One result", exit_code: 0 });
    event(5, "finished", { partial: false, stop_reason: "finish", summary: "One result", exit_code: 0 });
  }
  process.stdout.write(JSON.stringify({ v: 1, id: cmd.id, cmd: cmd.cmd, ok: true, result }) + "\n");
  if (cmd.cmd === "shutdown") process.exit(0);
});
`;

describe("P014 real JSONL process recovery", () => {
  it("recovers a missing predecessor as one status snapshot and finishes the same task once", async () => {
    const root = mkdtempSync(join(tmpdir(), "sq-jsonl-"));
    roots.push(root);
    const work = join(root, "work");
    mkdirSync(work);
    const events: BridgeEvent[] = [], commands: string[] = [];
    const supervisor = new CycleSupervisor({
      cli: process.execPath, sessionDir: join(root, "state"), configForFolder: () => "unused",
      grants: new GrantLedger(), emit: event => events.push(event),
      sidecarFactory: (_cli, _argv, _cwd, callbacks) => {
        const child = new SidecarProcess(process.execPath, ["-e", fixture], root, callbacks);
        const send = child.sendCommand.bind(child);
        child.sendCommand = (command, opts) => { commands.push(String(command.cmd)); return send(command, opts); };
        return child;
      },
    });
    try {
      const launch = { text: "Inspect", approval: "careful", phase: "build" };
      supervisor.grantCycle({ folderId: "folder", folderPath: work, params: launch });
      await supervisor.startCycle({ folderId: "folder", folderPath: work, params: { ...launch, cycle: "c-jsonl" } });
      await expect.poll(() => events.filter(e => e.kind === "cycleSnapshot").length).toBe(1);
      expect(events.filter(e => e.kind === "cycleSnapshot")).toMatchObject([{ cycle: "c-jsonl", snapshot: {
        last_seq: 3, session: "s-jsonl", pending_questions: [{ question_id: "current" }],
      } }]);
      const stopFollow = supervisor.subscribeFollow({ streamId: "reconnected", folderId: "folder", cycle: "c-jsonl", afterSeq: 1 });
      expect(events.filter(e => e.kind === "cycleSnapshot")).toHaveLength(2);
      await supervisor.forwardCommand({ op: "cycle.answer", folderId: "folder", params: {
        cycle: "c-jsonl", questionId: "current", text: "Keep it",
      } });
      stopFollow();
      expect(commands.filter(c => c === "start")).toHaveLength(1);
      expect(commands.filter(c => c === "status")).toHaveLength(1);
      expect(commands.filter(c => c === "answer")).toHaveLength(1);
      const terminal = events.filter(e => e.kind === "cycle" && e.envelope.event === "finished");
      // The global projection and optional follow may each receive it, with one event identity.
      expect(new Set(terminal.map(e => e.kind === "cycle" ? e.envelope.event_id : ""))).toEqual(new Set(["ev-5"]));
      expect(supervisor.status({ folderId: "folder", folderPath: work, params: {} }).frames[0]!.cycles)
        .toMatchObject([{ cycle: "c-jsonl", session: "s-jsonl", state: "completed", last_seq: 5, pending_questions: [] }]);
    } finally {
      await supervisor.shutdown(2_000);
    }
  });
});
