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
      launch: { text: "Fold steps", approval: "careful", phase: "build", budget: { seconds: 600 }, project: null },
    });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    const toggle = screen.getByRole("button", { name: /Turn process/ });
    const steps = document.getElementById(toggle.getAttribute("aria-controls")!);
    expect(steps).not.toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(steps?.hidden).toBe(true);

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(steps?.hidden).toBe(false);
    expect(screen.getByText(/Fake-core read workspace overview/)).toBeTruthy();
  });
});
