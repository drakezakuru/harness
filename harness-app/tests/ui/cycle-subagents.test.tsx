// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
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
    expect(container.querySelector(".cy-subagent-row")).toBeTruthy();
    const stylesheet = resolve("src/renderer/cycle/components/status-card.css");
    expect(readFileSync(stylesheet, "utf8")).toMatch(/\.cy-subagent-row\s*\{[^}]*min-height:\s*44px\b/);

    transport.stop("c-sa", "graceful");
    await waitFor(() => expect(screen.getByText(/Ended · Analyze:/)).toBeTruthy());
  });
});
