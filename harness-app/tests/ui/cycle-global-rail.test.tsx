// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import GlobalCycleRail from "../../src/renderer/cycle/components/GlobalCycleRail";

afterEach(cleanup);

describe("GlobalCycleRail", () => {
  it("lists active cycles across folders and stops one or all cleanly", async () => {
    const transport = new FakeCycleTransport();
    const baseDraft = {
      goal: "Run checks",
      preset: "custom" as const,
      role: "lead",
      permission: "ask" as const,
      planBeforeEdit: false,
      deadlineKind: "minutes" as const,
      deadlineMinutes: 10,
      network: "denied" as const,
      usageTracked: false,
      overrideBadge: false,
    };
    transport.startCycle({ cycleId: "c-a", folderId: "f-a", folderToken: "sha256:aaa", folderName: "alpha", draft: baseDraft });
    transport.startCycle({ cycleId: "c-b", folderId: "f-b", folderToken: "sha256:bbb", folderName: "beta", draft: baseDraft });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <GlobalCycleRail />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByText("alpha")).toBeTruthy();
    expect(screen.getByText("beta")).toBeTruthy();

    const stopButtons = screen.getAllByRole("button", { name: "Stop" });
    expect(stopButtons).toHaveLength(2);
    fireEvent.click(stopButtons[0]!);

    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("stopped"));
    expect(transport.listAll()[1]?.state).toBe("running");

    fireEvent.click(screen.getByRole("button", { name: "Stop all" }));
    await waitFor(() => expect(transport.listAll()[1]?.state).toBe("stopped"));
  });
});
