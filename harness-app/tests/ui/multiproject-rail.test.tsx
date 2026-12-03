// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import GlobalCycleRail from "../../src/renderer/cycle/components/GlobalCycleRail";

afterEach(cleanup);

describe("Multiproject GlobalCycleRail isolation", () => {
  it("tracks independent cycles per folder and stops individual folder without stopping sibling", async () => {
    const transport = new FakeCycleTransport();
    const base = {
      goal: "Check project",
      preset: "audit" as const,
      role: "critic-general",
      permission: "read_only" as const,
      planBeforeEdit: false,
      deadlineKind: "minutes" as const,
      deadlineMinutes: 15,
      network: "denied" as const,
      usageTracked: false,
      overrideBadge: false,
    };
    transport.startCycle({ cycleId: "c-p1", folderId: "folder-1", folderToken: "sha256:p1", folderName: "svc-auth", draft: base });
    transport.startCycle({ cycleId: "c-p2", folderId: "folder-2", folderToken: "sha256:p2", folderName: "svc-web", draft: base });

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <GlobalCycleRail />
        </CycleProvider>
      </LanguageProvider>,
    );

    const rows = screen.getAllByRole("listitem");
    expect(rows.map((r) => r.getAttribute("data-folder"))).toEqual(["folder-1", "folder-2"]);

    fireEvent.click(rows[0]!.querySelector("button")!);
    await waitFor(() => expect(transport.listAll().find((r) => r.cycle === "c-p1")?.state).toBe("stopped"));
    expect(transport.listAll().find((r) => r.cycle === "c-p2")?.state).toBe("running");
  });
});
