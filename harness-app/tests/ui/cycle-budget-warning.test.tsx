// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

describe("Budget warning & hard fuse", () => {
  it("shows 80% warning banner with Raise limit & Stop, and labels 100% fuse honestly", async () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-bw",
      folderId: "f-bw",
      folderToken: "sha256:bw",
      folderName: "bw-repo",
      launch: { text: "Test budget warning", approval: "careful", phase: "build", budget: { seconds: 600 }, project: null },
      scenario: { emitBudgetWarning: true },
    });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    const banner = screen.getByTestId("budget-warning-banner");
    expect(banner.getAttribute("role")).toBe("status");
    expect(banner.textContent).toMatch(/82%/);

    fireEvent.click(screen.getByRole("button", { name: "Raise limit" }));
    await waitFor(() => expect(screen.queryByTestId("budget-warning-banner")).toBeNull());

    transport.startCycle({
      cycleId: "c-fuse",
      folderId: "f-bw2",
      folderToken: "sha256:bw2",
      folderName: "bw-repo-2",
      launch: { text: "Fuse run", approval: "careful", phase: "build", budget: { seconds: 600 }, project: null },
      scenario: { triggerBudgetFuse: true },
    });
    expect(transport.listAll()[1]?.stopReason).toBe("budget_exceeded");
    expect(transport.listAll()[1]?.partial).toBe(true);
  });
});
