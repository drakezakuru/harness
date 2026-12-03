// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import FindingsCard from "../../src/renderer/cycle/components/FindingsCard";

afterEach(cleanup);

function makeFindingsTransport(permission: "read_only" | "ask", verified: boolean) {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: `c-f-${permission}-${verified}`,
    folderId: "f-find",
    folderToken: "sha256:find",
    folderName: "find-repo",
    draft: {
      goal: "Review code",
      preset: "audit",
      role: "reviewer",
      permission,
      planBeforeEdit: false,
      deadlineKind: "minutes",
      deadlineMinutes: 10,
      network: "denied",
      usageTracked: false,
      overrideBadge: false,
    },
  });
  if (!verified) {
    transport.pushFinding(`c-f-${permission}-${verified}`, {
      finding_id: "f-unverified",
      severity: "low",
      title: "Unverified location",
      reason: "Could not confirm exact line",
      verified_location: false,
      source_role: "reviewer",
      status: "open",
    });
  }
  return transport;
}

describe("FindingsCard", () => {
  it("disables Fix in read_only mode or on unverified findings", () => {
    const ro = makeFindingsTransport("read_only", true);
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={ro} initialEngineMode="fake">
          <FindingsCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect((screen.getByRole("button", { name: "Fix" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Dismiss" }) as HTMLButtonElement).disabled).toBe(false);
    cleanup();

    const unv = makeFindingsTransport("ask", false);
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={unv} initialEngineMode="fake">
          <FindingsCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    const fixBtns = screen.getAllByRole("button", { name: "Fix" }) as HTMLButtonElement[];
    expect(fixBtns[0]?.disabled).toBe(false);
    expect(fixBtns[1]?.disabled).toBe(true);
  });

  it("triages findings via Fix / Dismiss / Clarify cleanly", async () => {
    const t = makeFindingsTransport("ask", true);
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={t} initialEngineMode="fake">
          <FindingsCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Fix" }));
    await waitFor(() => expect(t.listAll()[0]?.findings[0]?.status).toBe("fixed"));
  });
});
