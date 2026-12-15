// W046-10 (Z3): contract 2 child events pass the main normalizer and land in the renderer store.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { normalizeAndValidateEvent, SequenceTracker } from "../src/main/cycle/normalizer";
import { ProtocolValidationError } from "../src/main/cycle/protocol";
import {
  newRealRun,
  projectCycleEvent,
  realCycleReducer,
  selectActiveSubagents,
  selectTaskProgress,
  subagentElapsedMs,
} from "../src/renderer/cycle/reducer";
import type { CycleRunSnapshot } from "../src/renderer/cycle/types";

const FIXTURES = resolve(__dirname, "fixtures");

function ndjson(path: string): Array<Record<string, unknown>> {
  return readFileSync(path, "utf8").split(/\r?\n/).filter((l) => l.trim()).map((l) => JSON.parse(l) as Record<string, unknown>);
}

function project(events: Array<Record<string, unknown>>, upTo = events.length): CycleRunSnapshot {
  let runs: CycleRunSnapshot[] = [newRealRun(String(events[0]!["cycle"]), "f-1", "repo")];
  for (const ev of events.slice(0, upTo)) {
    runs = realCycleReducer(runs, { type: "event", cycle: String(ev["cycle"]), folderId: "f-1", envelope: ev });
  }
  return runs[0]!;
}

describe("child_spawned / child_step / child_finished (contract 2)", () => {
  const stream = ndjson(resolve(FIXTURES, "child-events.ndjson"));

  it("the fixture follows contract 2 exactly and passes normalizer + seq tracker unchanged", () => {
    const tracker = new SequenceTracker();
    const kinds = new Set<string>();
    for (const ev of stream) {
      const out = normalizeAndValidateEvent(ev);
      expect(out).toEqual(ev);
      expect(tracker.accept(out)).toBe("ok");
      const name = String(ev["event"]);
      const own = Object.keys(ev).filter((k) => !["v", "event", "event_id", "seq", "cycle", "session", "ts", "step", "agent"].includes(k)).sort();
      if (name === "child_spawned") expect(own).toEqual(["child_id", "color", "goal", "model", "parent", "role"]);
      if (name === "child_step") {
        expect(own).toEqual(["child_id", "detail", "kind", "label", "ms"]);
        kinds.add(String(ev["kind"]));
      }
      if (name === "child_finished") expect(own).toEqual(["child_id", "state", "summary"]);
    }
    expect([...kinds].sort()).toEqual(["cmd", "edit", "read", "search", "text", "thought"]);
  });

  it("projects colour, model, live steps and states into CycleSubagent; selectors count active and tasks", () => {
    const midway = project(stream, 11); // after waiting_children, before any finish
    expect(midway.state).toBe("waiting_children");
    expect(selectActiveSubagents(midway).map((c) => [c.child_id, c.color])).toEqual([["root.1", "teal"], ["root.2", "violet"]]);
    expect(selectTaskProgress(midway)).toMatchObject({ done: 0, total: 2, source: "subagents" });
    const scout = midway.subagents.find((c) => c.child_id === "root.1")!;
    expect(scout).toMatchObject({ role: "scout", model: "qwen3-coder", state: "running", goal: "Найти все места сохранения сессии" });
    expect(scout.steps.map((s) => s.kind)).toEqual(["search", "read"]);
    expect(scout.steps[0]).toEqual({ kind: "search", label: "Искал", detail: "save_bookmark|fork_at_turn|checkpoint", ms: 910 });
    expect(subagentElapsedMs(scout, Date.parse("2026-12-15T12:00:14.000Z"))).toBe(10_000);

    const end = project(stream);
    expect(end.state).toBe("completed");
    const [a, b] = end.subagents;
    expect(a).toMatchObject({ child_id: "root.1", state: "completed", summary: "Найдено 3 механизма", color: "teal" });
    expect(a!.steps).toHaveLength(3);
    expect(b).toMatchObject({ child_id: "root.2", state: "failed", summary: "Модель не ответила", model: "inherit" });
    expect(b!.steps.map((s) => s.kind)).toEqual(["thought", "cmd", "edit"]);
    expect(subagentElapsedMs(a!)).toBe(Date.parse("2026-12-15T12:00:13.000Z") - Date.parse("2026-12-15T12:00:04.000Z"));
    expect(selectActiveSubagents(end)).toEqual([]);
    expect(selectTaskProgress(end)).toMatchObject({ done: 2, total: 2 });
  });

  it("an old stream without child_* events normalizes and projects exactly as before", () => {
    const old = ndjson(resolve(FIXTURES, "protocol", "events.jsonl")).filter((ev) => ev["event"] !== "ready");
    const legacy = stream.filter((ev) => !String(ev["event"]).startsWith("child_"));
    for (const ev of [...old, ...legacy]) expect(normalizeAndValidateEvent(ev)).toEqual(ev);
    // Re-sequence the legacy part of the child fixture so it is a valid stream on its own.
    const resequenced = legacy.map((ev, i) => ({ ...ev, seq: i + 1 }));
    const run = project(resequenced);
    expect(run.subagents.map((c) => ({ id: c.child_id, state: c.state, steps: c.steps, color: c.color }))).toEqual([
      { id: "root.1", state: "completed", steps: [], color: undefined },
      { id: "root.2", state: "failed", steps: [], color: undefined },
    ]);
    expect(run.state).toBe("completed");
  });

  it("rejects malformed child events (unknown kind, missing id, unknown field, bad ms)", () => {
    const base = stream.find((ev) => ev["event"] === "child_step")!;
    for (const bad of [
      { ...base, kind: "browse" },
      { ...base, child_id: "" },
      { ...base, secret: "x" },
      { ...base, ms: -1 },
      { ...stream.find((ev) => ev["event"] === "child_finished")!, state: "" },
      { ...stream.find((ev) => ev["event"] === "child_spawned")!, role: 7 },
    ]) {
      expect(() => normalizeAndValidateEvent(bad)).toThrow(ProtocolValidationError);
    }
  });

  it("caps a child feed at 200 steps and ignores child events after the cycle is terminal", () => {
    let run = project(stream, 4);
    for (let i = 0; i < 250; i++) {
      run = projectCycleEvent(run, { v: 1, event: "child_step", seq: 100 + i, child_id: "root.1", kind: "read", label: `f${i}`, ms: 1 });
    }
    const scout = run.subagents.find((c) => c.child_id === "root.1")!;
    expect(scout.steps).toHaveLength(200);
    expect(scout.steps.at(-1)!.label).toBe("f249");
    const ended = project(stream);
    expect(projectCycleEvent(ended, { v: 1, event: "child_step", seq: 999, child_id: "root.1", kind: "read", label: "late" })).toBe(ended);
  });
});
