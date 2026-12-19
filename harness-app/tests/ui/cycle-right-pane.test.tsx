// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { newRealRun } from "../../src/renderer/cycle/reducer";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";
import CycleRightPane from "../../src/renderer/shell/CycleRightPane";
import { cycleAgentTabId, cycleTabId } from "../../src/renderer/shell/cycleTabs";

let studioState: Record<string, unknown>;
vi.mock("../../src/renderer/studio", () => ({ useStudio: () => studioState }));

afterEach(cleanup);

function run(cycle: string, state: CycleRunSnapshot["state"]): CycleRunSnapshot {
  const value = newRealRun(cycle, "folder-1", "Project", {
    text: `goal for ${cycle}`, approval: "careful", phase: "build", budget: {}, project: "folder-1",
  });
  value.state = state;
  value.plan = { plan_id: `plan-${cycle}`, summary: `plan summary ${cycle}`, files_planned: [`${cycle}.ts`], risks: [] };
  value.pendingPlan = null;
  value.rewindPoints = [{ id: `checkpoint-${cycle}`, labelEn: `checkpoint ${cycle}`, labelRu: `точка ${cycle}`, step: 1, kind: "last_checkpoint" }];
  return value;
}

function mount(tab: string, runs: CycleRunSnapshot[]) {
  studioState = {
    tab, tabs: [tab], closedTabs: [], openTab: vi.fn(), closeTab: vi.fn(), reopenTab: vi.fn(), hidePane: vi.fn(),
  };
  const fake = new FakeCycleTransport();
  return render(<LanguageProvider><CycleProvider fakeTransport={fake} initialEngineMode="fake" initialRuns={runs} folderId="folder-1"><CycleRightPane /></CycleProvider></LanguageProvider>);
}

describe("cycle-scoped inspector tabs", () => {
  it("keeps an older plan tab bound to its original cycle after a newer run starts", async () => {
    const older = run("cycle-old", "completed");
    const newer = run("cycle-new", "running");
    newer.plan = { ...newer.plan!, summary: "newer plan summary", files_planned: ["newer.ts"] };
    mount(cycleTabId("cycle-plan", older.cycle), [older, newer]);
    expect(await screen.findByText("plan summary cycle-old")).toBeTruthy();
    expect(screen.queryByText("newer plan summary")).toBeNull();
    expect(screen.getByText("cycle-old.ts")).toBeTruthy();
  });

  it("keeps a child tab bound to the cycle encoded in its tab id", async () => {
    const older = run("cycle-old", "completed");
    const newer = run("cycle-new", "running");
    older.subagents = [{ child_id: "child-1", parent: "root", role: "Older scout", goal: "Inspect the old run", background: false, state: "completed", steps: [] }];
    newer.subagents = [{ child_id: "child-1", parent: "root", role: "Newer scout", goal: "Inspect the new run", background: false, state: "running", steps: [] }];
    mount(cycleAgentTabId(older.cycle, "child-1"), [older, newer]);
    expect(await screen.findByRole("heading", { name: "Older scout" })).toBeTruthy();
    expect(screen.getByText("Inspect the old run")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Newer scout" })).toBeNull();
  });

  it("passes the selected historical run to rewind instead of the active run", async () => {
    const older = run("cycle-old", "completed");
    const newer = run("cycle-new", "running");
    mount(cycleTabId("cycle-rewind", older.cycle), [older, newer]);
    await waitFor(() => expect(screen.getByRole("button", { name: "checkpoint cycle-old" })).toBeTruthy());
    expect(screen.queryByRole("button", { name: "checkpoint cycle-new" })).toBeNull();
  });
});
