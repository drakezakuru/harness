// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

describe("Turn Process Folding", () => {
  it("folds intermediate tool steps by default and expands cleanly on click", () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-fold",
      folderId: "f-fold",
      folderToken: "sha256:fold",
      folderName: "fold-repo",
      draft: {
        goal: "Fold steps",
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
    });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    const toggle = screen.getByRole("button", { name: /Turn process/ });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText(/Fake-core read workspace overview/)).toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(/Fake-core read workspace overview/)).toBeTruthy();
  });
});
