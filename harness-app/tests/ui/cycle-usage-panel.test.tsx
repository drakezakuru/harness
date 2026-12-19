// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { newRealRun, projectCycleEvent } from "../../src/renderer/cycle/reducer";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";

afterEach(cleanup);

function runWithUsage(usage: Record<string, unknown>): CycleRunSnapshot {
  const base = newRealRun("c-usage", "f-usage", "usage-repo", { text: "Tracked cost", approval: "careful", phase: "build", budget: {}, project: null });
  return projectCycleEvent(base, { v: 1, event: "cycle.started", seq: 1, step: 1 });
}

describe("Cycle usage panel truth", () => {
  it("shows Fake prefix, cache hit: n/a, and distinguishes estimated USD vs Not tracked", async () => {
    const first = render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[projectCycleEvent(runWithUsage({}), { v: 1, event: "usage", seq: 2, step: 1, tokens_in: 420, tokens_out: 180, usd: 0.012, tracked: true })]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    const summary = (await screen.findByTestId("usage-summary")).textContent ?? "";
    expect(summary).toContain("Fake ·");
    expect(summary).toContain("(estimated)");
    expect(summary).toContain("cache hit: n/a");
    first.unmount();

    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[runWithUsage({})]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect((await screen.findByTestId("usage-summary")).textContent).toContain("Not tracked");
  });
});
