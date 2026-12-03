// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

describe("Cycle usage panel truth", () => {
  it("shows Fake prefix, cache hit: n/a, and distinguishes estimated USD vs Not tracked", () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-u1",
      folderId: "f-u1",
      folderToken: "sha256:u1",
      folderName: "u1-repo",
      draft: {
        goal: "Tracked cost",
        preset: "custom",
        role: "lead",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "minutes",
        deadlineMinutes: 10,
        network: "denied",
        usageTracked: true,
        overrideBadge: false,
      },
    });

    const first = render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect(screen.getByTestId("usage-summary").textContent).toContain("Fake ·");
    expect(screen.getByTestId("usage-summary").textContent).toContain("(estimated)");
    expect(screen.getByTestId("usage-summary").textContent).toContain("cache hit: n/a");
    first.unmount();

    const t2 = new FakeCycleTransport();
    t2.startCycle({
      cycleId: "c-u2",
      folderId: "f-u2",
      folderToken: "sha256:u2",
      folderName: "u2-repo",
      draft: {
        goal: "Untracked cost",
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
        <CycleProvider fakeTransport={t2} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect(screen.getByTestId("usage-summary").textContent).toContain("Not tracked");
  });
});
