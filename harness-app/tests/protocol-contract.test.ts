import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { parsePermissionMode } from "../src/shared/permissions";
import { parseRequest } from "../src/shared/ipc";
import { reduceCycleState, ProtocolValidationError } from "../src/main/cycle/protocol";
import { newRealRun, projectCycleEvent } from "../src/renderer/cycle/reducer";
import {
  normalizeAndValidateEvent,
  SequenceTracker,
  validateCommandEnvelope,
  validateEventEnvelope,
} from "../src/main/cycle/normalizer";

const CORPUS_DIR = resolve(__dirname, "fixtures", "protocol");

function readJsonl(name: string): Array<Record<string, unknown>> {
  return readFileSync(resolve(CORPUS_DIR, name), "utf8")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => JSON.parse(line) as Record<string, unknown>);
}

describe("protocol contract & Golden JSONL corpus", () => {
  it("permission_mode_enum rejects localized strings and never", () => {
    expect(parsePermissionMode("read_only")).toBe("read_only");
    expect(parsePermissionMode("ask")).toBe("ask");
    expect(parsePermissionMode("full")).toBe("full");
    for (const bad of ["never", "smart", "always", "Local", "Локально", "", null]) {
      expect(() => parsePermissionMode(bad)).toThrow();
    }
  });

  it("validates every command in golden commands.jsonl", () => {
    const cmds = readJsonl("commands.jsonl");
    expect(cmds.length).toBeGreaterThan(0);
    for (const cmd of cmds) {
      if (cmd["cmd"] === "plan.approve") {
        expect(() => validateCommandEnvelope(cmd, { state: "waiting_plan", permission: "ask" })).not.toThrow();
      } else if (cmd["cmd"] === "findings.triage") {
        expect(() => validateCommandEnvelope(cmd, { state: "running", permission: "ask" })).not.toThrow();
      } else {
        expect(() => validateCommandEnvelope(cmd)).not.toThrow();
      }
    }
  });

  it("validates every canonical event in golden events.jsonl without aliases and with monotonic seq", () => {
    const events = readJsonl("events.jsonl");
    expect(events.length).toBeGreaterThan(0);
    const tracker = new SequenceTracker();
    for (const ev of events) {
      const validated = validateEventEnvelope(ev);
      expect(validated).not.toHaveProperty("type");
      expect(validated).not.toHaveProperty("cycleId");
      expect(validated).not.toHaveProperty("questionId");
      expect(validated).not.toHaveProperty("optionIndex");
      expect(validated).not.toHaveProperty("interrupted");
      expect(tracker.accept(validated)).toBe("ok");
    }
  });

  it("rejects every case in golden invalid.jsonl", () => {
    const invalidCases = readJsonl("invalid.jsonl");
    expect(invalidCases.length).toBeGreaterThan(0);
    for (const row of invalidCases) {
      const target = row["frame"] ?? row;
      const isCmd = typeof (target as Record<string, unknown>)["cmd"] === "string";
      const isEv = typeof (target as Record<string, unknown>)["event"] === "string";
      expect(() => {
        if (isCmd) {
          validateCommandEnvelope(target, { state: "running", permission: "read_only" });
        } else if (isEv) {
          validateEventEnvelope(target);
        } else {
          throw new ProtocolValidationError("invalid_request", "invalid frame");
        }
      }).toThrow();
    }
  });

  it("normalizes aliases in aliases.jsonl into canonical output", () => {
    const aliases = readJsonl("aliases.jsonl");
    expect(aliases.length).toBeGreaterThan(0);
    for (const row of aliases) {
      const input = (row["input"] ?? row) as Record<string, unknown>;
      const normalized = normalizeAndValidateEvent(input);
      expect(normalized).not.toHaveProperty("type");
      expect(normalized).not.toHaveProperty("cycleId");
      expect(normalized).not.toHaveProperty("questionId");
      expect(normalized).not.toHaveProperty("optionIndex");
      expect(normalized).not.toHaveProperty("interrupted");
    }
  });

  it("validates answers.jsonl valid and invalid answer envelopes", () => {
    const answers = readJsonl("answers.jsonl");
    expect(answers.length).toBeGreaterThan(0);
    for (const row of answers) {
      if (row["valid"] === false) {
        expect(() => validateCommandEnvelope(row)).toThrow();
      } else {
        expect(() => validateCommandEnvelope(row)).not.toThrow();
      }
    }
  });

  it("P020 background answers keep a separate foreground wait and use an optional boolean marker", () => {
    const answer = { v: 1, event: "question.answered", event_id: "answer-bg", seq: 3, cycle: "c-bg", session: "s-bg",
      ts: "2027-01-01T00:00:00Z", agent: "root", question_id: "background", answer: "accepted", by: "owner", background: true };
    expect(() => validateEventEnvelope(answer)).not.toThrow();
    for (const background of [1, null, "true"]) expect(() => validateEventEnvelope({ ...answer, background })).toThrow();
    for (const state of ["running", "waiting_user", "waiting_permission", "waiting_plan", "stopping"] as const) {
      expect(reduceCycleState(state, { event: "question", background: true }).state).toBe(state);
      expect(reduceCycleState(state, answer).state).toBe(state);
    }
    let run = projectCycleEvent(newRealRun("c-bg", "folder"), { event: "question", seq: 1, question_id: "background", text: "Later", background: true });
    expect(run.state).toBe("starting");
    run = projectCycleEvent(run, { event: "question", seq: 2, question_id: "foreground", text: "Now" });
    run = projectCycleEvent(run, answer);
    expect(run.state).toBe("waiting_user");
    expect(run.pendingQuestions.map(question => question.question_id)).toEqual(["foreground"]);
  });

  it("unblocks approved plans and gates review fixes in the triage window", () => {
    expect(reduceCycleState("waiting_plan", { event: "plan.approved", decision: "revise" }).state).toBe("running");
    expect(reduceCycleState("running", { event: "findings", awaiting_triage: true }).state).toBe("waiting_review");
    expect(reduceCycleState("waiting_review", { event: "findings", awaiting_triage: false }).state).toBe("running");
    expect(reduceCycleState("stopping", { event: "question.answered", by: "stop" }).state).toBe("stopping");
    const fix = { v: 1, id: "review-1", cmd: "findings.triage", finding_id: "item-1", action: "fix", safe_rel_path: "note.txt" };
    expect(() => validateCommandEnvelope(fix, { state: "running", permission: "ask" })).toThrow();
    expect(() => validateCommandEnvelope(fix, { state: "waiting_review", permission: "ask" })).not.toThrow();
  });

  it("anchors an explicitly resumed stream to the persisted sequence and still rejects gaps", () => {
    const tracker = new SequenceTracker();
    const resumed = { event: "cycle.resumed", seq: 42, event_id: "resumed" };
    expect(() => new SequenceTracker().accept(resumed)).toThrow();
    expect(() => new SequenceTracker().accept({ ...resumed, event: "step" }, { resume: true })).toThrow();
    expect(tracker.accept(resumed, { resume: true })).toBe("ok");
    expect(tracker.accept({ event: "step", seq: 43, event_id: "next" })).toBe("ok");
    expect(() => tracker.accept({ event: "step", seq: 45, event_id: "gap" })).toThrow();
  });

  it("P023 resource wait is a resumable partial terminal, not a model failure", () => {
    const paused = { v: 1, event: "finished", event_id: "resource-finish", seq: 3,
      cycle: "c-resource", session: "s-resource", agent: "root", ts: "2027-01-02T00:00:00Z",
      summary: "Queued work retained", partial: true, stop_reason: "waiting_resources", exit_code: 1 };
    expect(() => validateEventEnvelope(paused)).not.toThrow();
    expect(reduceCycleState("running", paused)).toEqual({ state: "stopped", partial: true });
    let run = projectCycleEvent(newRealRun("c-resource", "folder"), { event: "checkpoint", seq: 1, durable: true, step: 2 });
    run = projectCycleEvent(run, paused);
    expect(run.state).toBe("stopped");
    expect(run.isPausedWithCheckpoint).toBe(true);
    expect(run.stopReason).toBe("waiting_resources");
  });

  it("P023 task-bound legacy child events do not create stream gaps before the child feed", () => {
    const base = { v: 1, cycle: "c-task-child", session: "s-task-child", agent: "root", ts: "2027-01-02T00:00:00Z" };
    const frames = [
      { ...base, event: "child.started", seq: 1, event_id: "start-legacy", child_id: "root.1", parent: "root", role: "researcher", goal: "fixture", background: false, task_id: "held-task" },
      { ...base, event: "child_spawned", seq: 2, event_id: "start-feed", child_id: "root.1", parent: "root", role: "researcher", goal: "fixture", color: "teal", model: "inherit" },
      { ...base, event: "child.finished", seq: 3, event_id: "done-legacy", child_id: "root.1", status: "completed", summary: "Fixture read", stop_reason: "finish", partial: false, task_id: "held-task" },
      { ...base, event: "child_finished", seq: 4, event_id: "done-feed", child_id: "root.1", state: "completed", summary: "Fixture read" },
    ];
    const tracker = new SequenceTracker();
    for (const frame of frames) {
      const normalized = normalizeAndValidateEvent(frame);
      expect(tracker.accept(normalized)).toBe("ok");
    }
    expect(tracker.hasGap).toBe(false);
    expect(() => validateEventEnvelope({ ...frames[0], untrusted_extra: true })).toThrow();
  });

  it("enforces terminal truth table unambiguously (SID-09)", () => {
    expect(reduceCycleState("running", { event: "finished", partial: false, stop_reason: "finish" })).toEqual({
      state: "completed",
      partial: false,
    });
    expect(reduceCycleState("running", { event: "finished", partial: true, stop_reason: "budget_exceeded" })).toEqual({
      state: "stopped",
      partial: true,
    });
    expect(reduceCycleState("running", { event: "finished", partial: true, stop_reason: "model_error" })).toEqual({
      state: "error",
      partial: true,
    });
    expect(reduceCycleState("running", { event: "stopped", reason: "crash", partial: true })).toEqual({
      state: "crashed",
      partial: true,
    });
    expect(reduceCycleState("waiting_children", { event: "child.finished", status: "failed", partial: true })).toEqual({
      state: "running",
      partial: true,
    });
    expect(() =>
      parseRequest({
        type: "stream.start",
        op: "cycle.start",
        folderId: "00000000-0000-4000-8000-000000000001",
        permission: "ask",
        params: { goal: "hi", permission: "ask", role: "lead", network: "denied", ssh: true },
      }),
    ).toThrow();
  });
});
