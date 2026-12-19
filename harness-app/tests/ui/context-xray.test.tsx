// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import ContextXray from "../../src/renderer/cycle/components/ContextXray";
import { contextXrayFacts } from "../../src/renderer/cycle/context-xray";
import { newRealRun, projectCycleEvent } from "../../src/renderer/cycle/reducer";
import type { CycleLaunch, CycleRunSnapshot } from "../../src/renderer/cycle/types";

afterEach(() => { cleanup(); localStorage.clear(); });

// Contract 4 launch: the message is the goal; a plan launch keeps the rights of its access mode.
const launch: CycleLaunch = {
  text: "Inspect the docs and report gaps",
  approval: "careful",
  phase: "plan",
  budget: {},
  project: null,
};

function event(snap: CycleRunSnapshot, seq: number, name: string, fields: Record<string, unknown> = {}) {
  return projectCycleEvent(snap, { v: 1, event: name, seq, ...fields });
}

function sampleRun(): CycleRunSnapshot {
  let snap = newRealRun("c-xray", "f-1", "repo", launch);
  snap = event(snap, 1, "step", { step: 1, action: "read", phase: "completed" });
  snap = event(snap, 2, "step", { step: 1, action: "write", phase: "completed" });
  snap = event(snap, 3, "stage.started", { stage_id: "docs", stage: { id: "docs", index: 1, total: 1, title: "Inspect docs" } });
  snap = event(snap, 4, "stage.finished", {
    stage_id: "docs", status: "done", evidence: [{ check_id: "markdownlint", status: "pass", exit_code: 0, error_code: "" }],
  });
  snap = event(snap, 5, "findings", {
    findings: [{ finding_id: "f-1", severity: "low", title: "Stale example", reason: "Broken link", verified_location: true, source_role: "critic-general", status: "open" }],
  });
  snap = event(snap, 6, "child.started", { child_id: "c-xray.1", parent: "root", role: "critic-general", goal: "Check links" });
  snap = event(snap, 7, "permission.request", {
    permission_id: "p-1", action: "read", reason: "read docs", risk: "low", files: ["docs/example.md"],
  });
  snap = event(snap, 8, "usage", { tokens_in: 420, tokens_out: 180, usd: null, tracked: false });
  return snap;
}

describe("S134-28 Context X-Ray", () => {
  it("summarises request composition and run contents without a limit denominator", () => {
    const facts = contextXrayFacts(sampleRun());
    expect(facts.goalChars).toBe("Inspect the docs and report gaps".length);
    expect(facts.goalWords).toBe(6);
    expect(facts.role).toBe("lead");
    expect(facts.preset).toBe("custom");
    // A plan launch does not lower the permission (owner decision 2026-12-19): approve starts the build.
    expect(facts.permission).toBe("ask");
    expect(facts.network).toBe("denied");
    expect(facts.planBeforeEdit).toBe(true);
    expect(facts.turns).toBe(1);
    expect(facts.actions).toEqual([{ action: "read", count: 1 }, { action: "write", count: 1 }]);
    expect(facts.actionCount).toBe(2);
    expect(facts.stages).toBe(1);
    expect(facts.findings).toBe(1);
    expect(facts.checks).toBe(1);
    expect(facts.subagents).toBe(1);
    expect(facts.pending).toBe(1);
    expect(facts.tokensIn).toBe(420);
    expect(facts.tokensOut).toBe(180);
    expect(facts.usageReported).toBe(true);
  });

  it("renders informational counts and explicitly states that no token limit is applied", async () => {
    const { container } = render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[sampleRun()]}>
          <ContextXray />
        </CycleProvider>
      </LanguageProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: /chars · 1 steps · 2 actions/ }));

    const panel = screen.getByTestId("context-xray");
    expect(panel.textContent).toContain("Request composition");
    expect(panel.textContent).toContain("read ×1, write ×1");
    expect(screen.getByTestId("context-xray-usage").textContent).toBe("latest request: 420 in / 180 out tokens");
    const note = screen.getByTestId("context-xray-window").textContent ?? "";
    expect(note).toContain("no token limit");
    expect(note).toContain("informational");

    // A20: no progress bar, percentage or threshold in the informational view.
    expect(container.querySelector("progress")).toBeNull();
    expect(panel.textContent).not.toContain("%");
    expect(panel.textContent?.toLowerCase()).not.toContain("budget");
    expect(panel.getAttribute("role")).not.toBe("progressbar");
  });

  it("says usage is not reported instead of showing a fake zero window", () => {
    const snap = newRealRun("c-empty", "f-1", "repo");
    const facts = contextXrayFacts(snap);
    expect(facts.usageReported).toBe(false);
    expect(facts.tokensIn).toBe(0);
    expect(facts.usd).toBeNull();
  });
});
