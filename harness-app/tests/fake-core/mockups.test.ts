// W046-10 / W046-16 prerequisites (Z3): fake-core reproduces the approved mock-up states for W2 visual tests.
import { describe, expect, it } from "vitest";
import { applyMockup, FAKE_MOCKUP_SCREENS, FakeCycleTransport, MOCKUP_GOAL } from "../../src/renderer/cycle/fake-core";
import { selectActiveSubagents, selectTaskProgress, subagentElapsedMs } from "../../src/renderer/cycle/reducer";
import type { CycleLaunch } from "../../src/renderer/cycle/types";

const NOW = Date.parse("2026-12-15T12:00:00.000Z");
const launch: CycleLaunch = { text: "", approval: "smart", phase: "build", budget: {}, project: "f-1" };

function start(screen: (typeof FAKE_MOCKUP_SCREENS)[number]) {
  const transport = new FakeCycleTransport();
  return transport.startCycle({ cycleId: `c-${screen}`, folderId: "f-1", folderToken: "sha256:1111222233334444", folderName: "sqwidix",
    launch: { ...launch, text: "Спроектируй хранение пресетов сессий" }, scenario: { mockup: screen } });
}

describe("fake-core mock-up scenarios", () => {
  it("running: two live subagents with colours, models and feeds; tasks 3/5; no decision card", () => {
    const run = start("running");
    expect(run.state).toBe("running");
    expect(run.approval).toBe("smart");
    const active = selectActiveSubagents(run);
    expect(active.map((c) => [c.color, c.model, c.state])).toEqual([["teal", "qwen3-coder", "running"], ["violet", "qwen3-coder", "running"]]);
    expect(active[0]!.steps.map((s) => s.kind)).toEqual(["search", "read", "read", "text", "search"]);
    expect(new Set(run.subagents.flatMap((c) => c.steps.map((s) => s.kind)))).toEqual(new Set(["search", "read", "text", "thought", "cmd"]));
    expect(selectTaskProgress(run)).toMatchObject({ done: 3, total: 5 });
    expect(run.pendingQuestions).toEqual([]);
    expect(run.pendingPermission).toBeNull();
  });

  it("ask: subagents done, two questions with described options (1/2 paging)", () => {
    const run = start("ask");
    expect(run.state).toBe("waiting_user");
    expect(selectActiveSubagents(run)).toEqual([]);
    expect(run.pendingQuestions).toHaveLength(2);
    expect(run.pendingQuestions[0]!.options!.map((o) => o.id)).toEqual(["manifest", "snapshot", "full"]);
    expect(run.pendingQuestions[0]!.options!.every((o) => o.description)).toBe(true);
  });

  it("approve: write permission for presets.py with a +48 diff", () => {
    const run = start("approve");
    expect(run.state).toBe("waiting_permission");
    expect(run.pendingPermission).toMatchObject({ action: "write_file", files: ["harness/src/harness/presets.py"], risk: "medium" });
    expect(run.fileChanges).toEqual([expect.objectContaining({ path: "harness/src/harness/presets.py", status: "added", added: 48, removed: 0 })]);
    expect(run.fileChanges![0]!.unified_diff).toContain("+class Preset:");
    expect(run.tasks!.find((t) => t.active)?.title).toBe("Модуль presets.py");
  });

  it("plan: a pending plan; permission follows the launch", () => {
    const run = start("plan");
    expect(run.state).toBe("waiting_plan");
    expect(run.pendingPlan?.files_planned).toHaveLength(2);
    expect(run.permission).toBe("ask");
  });

  it("applyMockup is deterministic for a pinned clock and keeps a missing goal readable", () => {
    const base = start("running");
    const a = applyMockup({ ...base, goal: "" }, "running", NOW);
    const b = applyMockup({ ...base, goal: "" }, "running", NOW);
    expect(a).toEqual(b);
    expect(a.goal).toBe(MOCKUP_GOAL);
    expect(subagentElapsedMs(a.subagents[0]!, NOW)).toBe(12_000);
    expect(subagentElapsedMs(applyMockup(base, "ask", NOW).subagents[0]!, NOW)).toBe(10_000);
  });
});
