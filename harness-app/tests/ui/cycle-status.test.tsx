// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import StatusCard, { formatStageLabel } from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

function LockObserver() {
  const { midCycleLocked } = useCycle();
  return <span data-testid="mid-lock">{String(midCycleLocked)}</span>;
}

describe("Cycle StatusCard & stage rules", () => {
  it("hides fake stage when stages: [], hides /M when total: null, and locks permission mid-cycle", () => {
    expect(
      formatStageLabel({ id: "s1", index: 2, total: null, title: "Verify", status: "running" }, "en"),
    ).toBe("Stage 2: Verify (running)");

    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-no-stage",
      folderId: "f-st",
      folderToken: "sha256:st",
      folderName: "st-repo",
      draft: {
        goal: "Status check",
        preset: "custom",
        role: "lead",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "minutes",
        deadlineMinutes: 10,
        network: "denied",
        usageTracked: false,
        overrideBadge: false,
      },
      scenario: { emitStage: false },
    });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <LockObserver />
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.queryByTestId("cycle-stage-label")).toBeNull();
    expect(screen.getByTestId("mid-lock").textContent).toBe("true");
    expect(screen.getByText(/Step:\s*1/)).toBeTruthy();
  });
});
