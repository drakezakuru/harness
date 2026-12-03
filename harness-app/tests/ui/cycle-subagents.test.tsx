// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

describe("Cycle Subagent rows", () => {
  it("renders Running/Ended states and enforces 44px min-height for touch/narrow viewports", async () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-sa",
      folderId: "f-sa",
      folderToken: "sha256:sa",
      folderName: "sa-repo",
      draft: {
        goal: "Check subagent row layout",
        preset: "custom",
        role: "qa-engineer",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "minutes",
        deadlineMinutes: 10,
        network: "denied",
        usageTracked: false,
        overrideBadge: false,
      },
    });

    const { container } = render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByText(/Running · Analyze:/)).toBeTruthy();
    const row = container.querySelector(".cy-subagent-row") as HTMLElement;
    expect(row.style.minHeight).toBe("44px");

    transport.stop("c-sa", "graceful");
    await waitFor(() => expect(screen.getByText(/Ended · Analyze:/)).toBeTruthy());
  });
});
